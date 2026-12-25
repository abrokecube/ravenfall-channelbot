# Commands and credits

## Command framework

`bot/commands/` is an in-house framework, separate from `twitchAPI`'s command system.

| File | Holds |
| --- | --- |
| `event_manager.py` | `EventManager`: event sources, dispatchers, cogs, `process_event`, `execute_text` |
| `event_sources.py` | `TwitchAPIEventSource` and `KickEventSource`: turn chat messages into events and assign roles |
| `events.py` | `MessageEvent`, `CommandEvent`, `TwitchMessageEvent`, `KickMessageEvent`, `TwitchRedemptionEvent`, `KickRedemptionEvent` |
| `dispatchers.py` | `CommandDispatcher`, `TwitchRedeemDispatcher`, `SimpleDispatcher` |
| `listeners.py` | `CommandListener` builds parameters from the signature and docstring |
| `decorators.py` | `command`, `parameter`, `cooldown`, `checks`, `verification`, `on_match`, `on_message`, `on_twitch_redeem` |
| `checks.py` | `MinPermissionLevel`, `HasRole`, `ChatOnly` (Twitch or Kick chat, not `execute_text` elsewhere), `TwitchOnly`, `FunctionCheck` |
| `bans.py` | `CommandBans` (`global_context.command_bans`): who may not use which commands |
| `converters.py` | `RFChannelConverter`, `RFItemConverter`, `TwitchUsername` (a player's name), `AccountName` (somebody for `find_user`), `RFSkill`, `Choice`, `RangeInt` and others |
| `cog.py` | `Cog` collects decorated methods; `setup` and `stop` are the lifecycle hooks |
| `global_context.py` | `GlobalContext`: what cogs reach through `self.global_context` |
| `enums.py`, `exceptions.py` | `UserRole`, `BucketType`, `Prefixes`, and `CommandError` and friends |

### Two prefixes

Chat commands answer on two prefixes: `BOT_COMMAND_PREFIX` (default `!`) for
this bot's own commands, and `HELPER_COMMAND_PREFIX` (default `?`) for the
merged ravenhelper-bot commands (ravenhelper-bot's commands are being ported in
later phases). `main.py` registers one `CommandDispatcher` per prefix,
keyed by `Dispatcher.Command` and `Dispatcher.HelperCommand`; each keeps its own
command names, so a command called `character` can exist on both prefixes with
different implementations and neither clashes.

Which prefix a command answers on comes from `prefixes=` (or its alias
`dispatchers=`, which takes `Dispatcher` ids):

| Form | Answers on |
| --- | --- |
| `@command(name='x')` | `!` only (the default, so existing commands are unchanged) |
| `@command(name='x', prefixes=Prefixes.HELPER)` | `?` only |
| `@command(name='x', prefixes=Prefixes.BOTH)` | both `!` and `?` |

A cog sets a default for all its commands with the `default_dispatchers` class
attribute, so a ported cog sets it once instead of flagging every command:

```python
class PortedCog(Cog):
    default_dispatchers = Prefixes.HELPER  # or Prefixes.BOTH

    @command(name='character')
    async def character(self, ctx: CommandEvent):
        ...
```

A command registered on both prefixes is one listener, so it shares a cooldown
and its state, and runs exactly once per message: a message starts with one
prefix, so only one dispatcher claims it. `ctx.prefix` is the prefix that message
used, and usage and error replies show that one.

`!help` and `?help` are the same command and produce identical output. The
listing combines both dispatchers and shows each command with the prefix(es) it
answers on (`!char`, `?char`, `!remind/?remind`), and `help <name>` with either
prefix searches both. `BotHelpStore` (the AI help tool) reads the same combined
listing. With the public site set up, the full listing is the site's `/help` page
rather than a paste (see [The public site](architecture.md#the-public-site)).

### Writing a command

```python
class MyCog(Cog):
    @command(name='rfrestart', aliases=['rf restart'])
    @parameter("channel", aliases=["channel", "c"], converter=RFChannelConverter)
    @checks(MinPermissionLevel(UserRole.MODERATOR))
    async def rfrestart(self, ctx: CommandEvent, seconds: int = 30, *, channel: RFChannel = 'this'):
        """Help text comes from the docstring.

        Args:
            channel: Target channel.
        """
```

Command names match longest first and may contain spaces, so `rf restart` works
as an alias.

- Positional arguments are positional in chat, and keyword-only arguments are flags.
- `RFChannelConverter`'s default of `'this'` resolves to the current room.
- Raise `CommandError` to reply with an error message.
- Roles come from `TwitchAPIEventSource`: `BOT_USER_ID` and `OWNER_TWITCH_ID` are
  `BOT_ADMINISTRATOR`, the broadcaster and lead moderators are `ADMINISTRATOR`, and
  moderators are `MODERATOR`. Redemptions always run as `USER`.
- `TwitchRedeemDispatcher` refunds a redemption automatically if the handler raises. It runs the
  `on_twitch_redeem` handlers for Twitch and for Kick (`KickRedemptionEvent`, from `bot/kick/rewards.py`).
  The decorator's `max_age`, `refund_after_crash` and `lane` only matter on Kick. Set `refund_after_crash`
  only when a handler that was cut off can't have given anything. See [Rewards](kick.md#rewards).
- Messages are limited to 500 characters. `TwitchMessageEvent` sends over HTTP and
  falls back to IRC. `KickMessageEvent` has no `/me`, and waits at most 5 s for Kick.
- `name:value` is a flag, except `kick:name` and `twitch:name`, which are people.

### Commands from Kick chat

Every command works from Twitch and from Kick, unless the table below says otherwise. Kick's run on
the bot's main loop, so one that blocks holds up the towns. When writing a command:

- `ctx.message.author_id` is a [user id](#users-on-twitch-and-kick) on both, and `room_id` the town's
  key. Only Twitch's events have `bot_twitch`, `channel_twitch` and `twitch_chat`.
- **A Kick login isn't a name in the game.** The game has the Ravenfall account's name there, and the
  player with a chatter's Kick name can be somebody else. `game_player` (`bot/chatplayer.py`) finds the
  chatter's player by their characters, and raises `NotPlaying` with a message for chat when it
  can't. Use the `name` it gives, and its `sender`, for everything sent to the game. `named_player` does the same
  for somebody named in a command. A Twitch chatter in a Twitch town is still found by login.
- A player who just joined isn't known until RavenNest has said whose character it is. The
  chatter is told to try again in a minute.
- When two players in a Kick town have the same name, nothing is sent to it: the game would pick one.
- For somebody named in a command, use `find_user` with `prefer=chat_platform(ctx.message)`.
- An answer that starts with `!` or `?` gets a `·` in front on Kick. The official RavenBot runs
  commands from every account.

| Command | On Kick |
| --- | --- |
| `!credits buy`, `!autorefund`, `!exchange`, `!giftto` | Go to the player found by character |
| `!loot` | What was recorded under the chatter's user id, or under their player's name in this town |
| `!stock all` | The link shows the asker's own characters and credits only if they have a linked Twitch login |
| `!exprate`, `!character`, `!big`, `!small` | Without a name: the chatter's own player. With one: the player with that name in the game |
| `?training`, `?items`, `?where` and the other character lookups | By the chatter's Ravenfall account. Somebody else is found by Kick name first |
| `!control` | The streamer's characters are found by character id. In a town with the official RavenBot the bot posts the game's answer |
| `!towerrestart` | Opened again as the starter's own player |
| `!remind` | Pings on the platform it was set on, without `/me` |
| `!ask` | See [below](#ask-on-kick) |
| `?hello`, `!help`, stock, credits, queue, bans, town commands | The same |

### Command bans

`bot/commands/bans.py` (`CommandBans`, on `global_context.command_bans`) keeps one ban
list for every `!` and `?` command, in every town. It is saved in `command_bans`, loaded
in `main.py` before the cogs and read from memory. `CommandDispatcher` checks it before
each command's checks and cooldown, also for `execute_text`, and replies "You can't use
!exchange." at most once a minute per user. Each attempt is logged to `commands.log`.

- **Commands** (`bot/cogs/command_bans.py`, `UserRole.ADMINISTRATOR`): `!cmdban <user>
  <commands>` (separated by commas, or `all`; `--for=7d`, `--reason="..."`),
  `!cmdunban <user> [commands]` and `!cmdbans [user]`. `!control ban` and `!aiban` write
  to the same list, as `control` and `ask`.
- **Commands match** by their own name, so a ban covers every alias. It also covers
  subcommands: `stock` covers `stock all`, not the other way round. A name that is
  different commands on `!` and `?` bans both.
- **Users match** by the [user id](#users-on-twitch-and-kick) found at ban time. The login
  only counts when none was found, and only on its own platform. The bot and its owner can't
  be banned, on either platform.
- **Names** (`find_user`): a plain name is somebody on the platform of the chat it was said
  in, or on the other one when nobody there has it. `kick:name` and `twitch:name` say which.
  Without Twitch, names are looked up among the players the bot has seen. A name several
  of those had gives no id, so the ban goes by name.
- **Kick users** keep their bans when they link or unlink their Twitch login.
- **Work done outside the dispatcher** has to ask `is_banned` itself: plain replies to
  `!ask` answers, `!aisessions` and `!aiprefs` (all under `ask`), and yes/no tower votes. Give it the
  chatter's `platform`.
- Game commands and channel point rewards aren't covered.
- The old `control_banned_users` and `ai_help_banned_users` rows are moved over at
  startup. An older build of the bot doesn't see them after that.

### Cooldowns

`cooldown` takes one `BucketType` or a list. A list means all of them must match, so
`[BucketType.USER, BucketType.CHANNEL]` is per user in each room. `MessageEvent` and
`CommandEvent` supply the keys through `get_bucket_key`. `GUILD` means the same as
`CHANNEL`, because Twitch has no guilds.

`bot/cooldown.py` and `bot/commands/cooldown.py` both define `Cooldown`. The first
is what `RFChannel` uses.

## Cogs

Added in this order in `main.py`:

| Cog | File | Commands |
| --- | --- | --- |
| `HelpCog` | `bot/cogs/help.py` | Help |
| `ExampleCog` | `bot/cogs/example.py` | Only with `COMMAND_TESTING=1` |
| `TestingCog` | `bot/cogs/testing.py` | Framework test commands |
| `RedeemCog` | `bot/cogs/redeem.py` | `createreward`, `createrewards` (Kick) |
| `RedeemRFCog` | `bot/cogs/redeem_rf.py` | Redeems, credits, stock, scroll queue |
| `ExchangeCog` | `bot/cogs/exchange.py` | `exchange` (craft, uncraft, cancel, pending, log) |
| `LootCog` | `bot/cogs/loot.py` | `loot` (the loot log, in place of the game's `!loot`) and the hourly loot purge |
| `TowerVoteCog` | `bot/cogs/tower_vote.py` | `towerrushstop` and `towerrestart`: chat votes in place of the game's `!tower rush stop` and `!tower close` |
| `AutoJoinRefundCog` | `bot/cogs/autojoin_refund.py` | `autorefund`, `autorefund balance`, `autorefund total` (mod/admin), the *Claim auto join refund* reward, and the hourly purge |
| `ControlCog` | `bot/cogs/control.py` | `control` (chatter control of owner characters) and admin kill switch |
| `HelpersCog` | `bot/cogs/helpers.py` | `helper add`, `helper remove`, `helper list` (admin): the [helper accounts](architecture.md#helper-accounts). Only with `HELPER_REGISTRY_ENABLED=1` |
| `CommandBansCog` | `bot/cogs/command_bans.py` | `cmdban`, `cmdunban`, `cmdbans` |
| `GameCog` | `bot/cogs/game.py` | Restarts, `rfupdate`, `rfshutdown`, `rfstart`, scroll admin, backups |
| `InfoCog` | `bot/cogs/info.py` | Towns, events, uptime, system info, character stats |
| `HelperCharactersCog` | `bot/cogs/helper/characters.py` | Ported ravenhelper-bot `?` character lookups (RavenNest API versions) |
| `BotStuffCog` | `bot/cogs/bot.py` | `reload_strings`, `pausemon`, `resumemon`, watchdog process control |
| `DebugCog` | `bot/cogs/debug.py` | `debug`, `eval`, `translate` |
| `ReminderCog` | `bot/cogs/helper/reminders.py` | `remind` (`rem`, `r`) and `remind status` (`remind list`, `rem list`, ...), on both prefixes |
| `SmallTalkCog` | `bot/cogs/helper/smalltalk.py` | `hello` (`hi`), `goodbye` (`bye`) and owner-only `rf_reauth`, on `?` |
| `HelperTextCog` | `bot/cogs/helper/text.py` | `?materials` (and every gear-form alias), `?ematerials`, `?skills`, `?islands`, `?otherskills`, `?combatskills`, `?sailing`, `?enchanting`, `?slayer`, `?sourcecode` |
| `HelperRavenInfoCog` | `bot/cogs/helper/raveninfo.py` | `?multiplier`, `?ravenresponsetime` (owner) |
| `HelperItemsCog` | `bot/cogs/helper/items.py` | `?wood`, `?fish`, `?crops`, `?forage`, `?ores`, `?item`, `?req`, `?uses`, `?search`, `?value`, `?vendor`, `?fetchitems` (owner) |
| `HelperMarketCog` | `bot/cogs/helper/market.py` | `?market <item>` and `?market list` (newest, oldest, cheapest, expensive) |
| `AiHelpCog` | `bot/cogs/ai_help.py` | `!ask`, `!aisessions`/`!aisession`, AI help mod commands |

The `helper/` cogs are ravenhelper-bot components ported onto `?`: each sets
`Cog.default_dispatchers = Prefixes.HELPER`, `ctx.send` becomes
`ctx.message.send`, and `helper/itemsearch.py` does the fuzzy item lookup with
`get_item_split_query`.

`GameCog` also takes `?`-prefixed aliases of its commands, through an `on_message`
listener that calls `execute_text`.

`uptime` and `ping` answer on both prefixes. `uptime` is one reply with the town's
Ravenfall session and the bot process, both from `GlobalContext.started_at`.

## `!ask` conversations across channels

The bot runs only in its owner's channels, so a chatter's `!ask` conversations
belong to the chatter, not the channel. A follow-up (another `!ask`, or a Twitch
reply to one of its answers) in any channel can steer a running conversation or
resume a saved one that started in another; the update and answer go to the
channel the follow-up came from, and the model is told the conversation moved
(with the new channel's stream memories and chat). `!aisessions` and
`!aisession` show conversations from every channel, labelling each line with its
channel when a conversation spans several. The channel rate limit, the
`!aion`/`!aioff` switch, `!aistatus` counts and stream memories stay per channel.
The model's `chat_log` tool reads the asking channel by default and can read the
bot's other channels (the `channels.json` towns and the channels `!ask` is on
in), never any other. Details are in [ai-help-spec.md](ai-help-spec.md).

### `!ask` on Kick

- The model is told the chat is on Kick and the asker's name in the game, in the facts about the
  question. A question from Twitch looks as it always did. When a conversation moves from Kick to Twitch, it's
  told that too.
- Kick replies only say which message they answer, not what started the thread. A reply to one of the
  bot's answers, or to one's own `!ask`, is a follow-up.
- The data agent finds the asker's characters by their Ravenfall account, and never looks a Kick name
  up on Twitch.
- The chat log records Kick chat from the same events, the bot's own messages too. The public Twitch
  log mirrors aren't read for a town that is only on Kick, so it goes back 24 hours at most.
- Conversations, preferences, trust and limits are by user id, so a linked user has the same ones on both.

## Loot log

The game's `!loot` keeps its records in memory (`PlayerLootManager`), only for raid
and dungeon drops, and loses them when the player leaves or the game restarts. The
bot keeps 30 days of every player's loot in the `loot_records` table
(`bot/lootlog.py`) and answers `!loot` itself (`bot/cogs/loot.py`, towns only).
`RFChannel.process_ravenbot_message` drops RavenBot's `get_loot`, so the game never
sees it. `!control <player> loot` still goes to the game, and its `loot` reply is
still turned into a paste by `process_ravenfall_message`.

What is recorded, all of it only as announced in chat:

- **Drop bursts**, through `ChatBursts.on_drops`, called once per drop burst before
  its line goes out (even when the line is silenced) and from `flush()`. One row per
  player per item, the same item twice adds up `amount`, and the rows of a burst
  share an `event_id`. The raid victory line makes it `raid`. The dungeon victory line
  takes the kind of the town's last dungeon-like event (`RFChannel.loot_event`, set
  from `dungeon_spawned`, `gate_*`, `raid_start` and `break_*` and from each events
  query's `isgate`/`isbreak`, and kept after the event ends): `dungeon`, `gate`, or
  `break`, since a won v0.9.8 break posts the dungeon line (a game bug: it pays as a
  gate). Otherwise the loot announcement seen up to 15 s
  before the first drop does (`tower_cleared*`/`tower_boss_again` tower,
  `gate_vault_done`/`gate_race_won` gate, `pirates_held` pirates, `hero_chest` and the
  `wave_*over*`/`wave_retreat` lines hero wave), and a burst with none is `chest`.
- **One-player messages** (`ONE_PLAYER_KEYS`): treasure (`treasure_dig_item`,
  `treasure_map_dug`, `bottle_map`), found (`player_item_found*`), egg (the four egg
  keys), quest (`quest_done`, `quest_weekly_done`, `quest_event_done`,
  `quest_chain_finished`, `streamer_bounty_claimed`, read with `parse_reward`, which
  keeps items and skips coins, exp and loyalty points) and token (`sub_token_reward`,
  `tictactoe_won_token`).

Writes run in their own tasks (`LootRecorder`) and never hold up chat. Rewards the
game never announces (`*_finished_disconnected`, towns with drop messages off) are
missing.

`!loot [filter] [--time|-t 7d] [--player|-p name]`:

- The window is 2 days by default; `--time` (or a bare time in the filter, like
  `!loot 5d` or `!loot from 5 days ago`) takes `12h`, `3d`, `30d` or `all`, capped at
  30 days. `--player` works for everyone.
- The filter follows `PlayerLootManager.Query`: `raid` (breaks included), `dungeon` (gates included),
  `last raid`, `last dungeon` (the newest event of that source, however old), an item
  name as a substring, joined by ` and ` or ` or `; plus `break`, `gate`, `tower`, `hero wave`,
  `pirates`, `chest`, `treasure`, `found`, `egg`, `quest`, `token` and `last <source>`.
- The reply is GetLoot.cs's, newest first: `3x Iron Ore - from dungeon 2h 4m ago.`,
  with `Utility.FormatTime` times. One that doesn't fit in a chat message is the first
  3 and a Markdown paste (player, towns, window, a by-item table and every row).
- Empty answers use the game's words plus the window: `You have not looted anything
  yet (last 2 days).`, `The filter '…' did not yield any result (last 2 days).`
- `!loot clear` does nothing: no reply, no rows deleted.
- It searches every town's rows for the player. In chat, loot from a town other than the one
  `!loot` was typed in names its town (`Dragon Sword - from raid in town2 1d 3h ago.`); the
  paste names the towns and has a Town column for every row.

On Kick, `!loot` without a name takes the rows with the chatter's user id, plus those of their player's
name in the town they ask in that have no user id. Loot in Kick towns is recorded by name, without one.

`LootCog.purge` deletes rows older than 30 days every hour. The `!ask` data agent
reads the same log with its `search_loot` tool (`make_loot_tools`).

## Tower votes

The game's `!tower rush stop` and `!tower close` are votes among the players in the
tower, or act at once for the streamer and moderators. The bot takes both over
(`bot/cogs/tower_vote.py`, the votes in `bot/towervote.py`): `!towerrushstop` ends the
boss rush and `!towerrestart` closes the tower and opens it again. Both also answer to
every word the game takes (`!tower rush stop`, `!tower bossrush end`, `!tower close`,
`!tower stop`, `!tower vote close`, ...; `eventinfo.tower_rush_stop_aliases` and
`tower_close_aliases`), and `RFChannel.tower_vote_command` drops RavenBot's
`tower_command` for them so the game never sees it. The bot's own account is let
through: the freeze watch says `!tower rush stop` in chat (`RFChannel.stop_tower_rush`).

- Any chatter starts a 60 s vote, counted as their yes. Chat answers with a line that is
  just `yes` or `no`; a voter's last answer counts, and the command again is a yes. One
  vote at a time per town.
- Votes are counted by user id, so somebody linked who answers on both Twitch and Kick has one.
- More yes than no passes. A loss or a tie keeps that command from starting a vote in the
  town for 60 s.
- The streamer and moderators skip the vote (and decide an open one of the same kind).
- Refused up front: while the town restarts, with no rush on (`tower_rush_running`), or
  with nobody in the tower (`players`, `intower`). Checked again when a vote passes.
- Carried out with `RFChannel.force_tower_command`, which sends the `tower_command`
  straight to the game as the streamer (`IsBroadcaster`), so it needn't be a moderator's.
  A restart sends `close`, waits 5 s, then `!tower` as the chatter who started it
  (`send_tower_as`) to open it again; players with auto join follow. If they aren't
  playing, chat is told `!tower` opens it again. In a Kick town it's sent as their own player, by character.

## Reminders

`bot/cogs/helper/reminders.py` (`ReminderCog`), ported from ravenhelper-bot.

- `remind <time> [description]` (aliases `rem`, `r`), on both prefixes. `<time>` is
  minutes when bare, or carries a unit (`1h30m`, `2 days`), through
  `utils.parse_duration.parse_time`. Below 10 seconds it is refused.
- `remind status` (`remind list`, `rem status`, `rem list`, `r status`, `r list`)
  lists the caller's reminders in this channel.
- Rows live in the `reminders` table (plain columns, no foreign keys) and are
  loaded on `setup()`, so a restart keeps them. A reminder for a channel that is
  neither in the bot's Twitch channels nor one of its towns is dropped, once chat is connected.
- In memory, an end-time heap fires the earliest first (the timer task every
  0.25 s), and a per-channel-per-user list answers `status`. Sending goes through
  `GlobalContext.twitch_chat` by channel name; a failed send is retried every
  10 s until it works. One due while the bot isn't in its channel's chat waits, in the
  table too, until it is.
- `Reminder.platform` is where it was set (empty means Twitch), and it's only sent there: the
  same name on the other platform can be somebody else. So one set on Twitch waits while the town has no Twitch
  chat. On Kick a message Kick refused is tried again, and one that may have been posted isn't.

## Credits

The code is in `bot/cogs/redeem_rf.py`, with storage in `database/models.py`
(`UserCredits`, `UserCreditIdleEarn`, `UserCreditTransaction`) and helpers in
`database/utils.py` (`add_credits`, `get_user_credits`).

- **Spending safely**: hold `credit_locks[user_id]` (`bot/creditlocks.py`) from checking
  the balance until it's deducted, so a user can't spend the same credits twice. Use the id
  it gives (`async with credit_locks[author_id] as user_id`): a Kick user's can have changed.
  `add_credits` is an atomic SQL update that returns the transaction id, or -1.
- **Earning**: `idle_points` runs every 15 seconds and uses `idle_earn_rate` and
  `idle_earn_interval` on `Channel`. A gap over 40 seconds counts as rejoining, not
  as time earned. Idle earnings don't record a transaction. Credits also come from
  the `Get N item credits` and `lurking` redeems.
- **Buying items**: `credits buy` goes through `_buy_item`, which deducts only after
  `send_items` succeeds, and a partial send pays only for `items_sent`.
- **Prices**: `ITEM_VALUES_PATH`, by default `data/item_values.json`. A price of 0
  means not redeemable, and soulbound items are refused. `scripts/baseitemvalues.py`
  and `scripts/itemcreditprice.py` generate the price data.
- **Sending stock**: `bot/gifting.py` (`send_items`, `gift_once`, `send_coins`)
  gathers stock across the town's characters through `get_char_items` and
  `get_char_coins`, sends `RavenBotTemplates.gift_item` through `send_ravenfall`
  (`bot/gameio.py`), and reports it with `track_item_use` and `track_coin_use`.
  `gift_lock` (`channel_item_gift_locks`) serialises this per town. With
  `verify_recipient=True`, `gift_once` counts the recipient's items
  (`query_player_item_count`, a `!count` sent as them with `forward=False` so it stays
  out of chat) before each gift, and settles a gift that got no reply by counting
  again instead of treating it as failed. When that can't be settled it raises
  `UnconfirmedSendError` (`bot/gameio.py`), and nothing should be resent or refunded
  for it.

Keep the deduct-after-success order for anything else that spends credits.

## Users on Twitch and Kick

Everything the bot keeps about a person is under one number, their **user id**:

| Who | User id |
| --- | --- |
| A Twitch user | their Twitch id |
| A Kick user whose Ravenfall account has a Twitch login | that Twitch id |
| Any other Kick user | the negative of their Kick id |

Kick and Twitch ids are both plain numbers, and one person's Kick id can be another's Twitch
id. So a Kick id never goes in a table or a check by itself. `bot/identity.py` has it as a
`KickId`, which isn't a number, and `Identities` (`manager.identities`) turns it into a user
id. The columns are still called `twitch_id` in places, and hold user ids.

- **`await identities.resolve(KickId.parse(id), login=..., display_name=..., color=...)`**
  gives an `Identity`, with `user_id`. It can be called from any event loop. It waits for
  RavenNest at most 5 s, and people asking about the same user share one request.
- **`is_owner(platform, id)`** and **`is_bot(platform, id)`** check an id as the platform gave it,
  **`is_owner_user(user_id)`** and **`is_bot_user(user_id)`** a user id.
- **`kick_id_of(user_id)`** and **`identities.kick_id_for(user_id)`** go back to the Kick id.

**Who is linked** only RavenNest says, in the `connections` it lists with a character. The
answer has to list the Kick login itself. These prove nothing: the same name on both
platforms, the account id in a RavenBot message (it only says which account to ask about),
and the Kick id the game has for a player (the game also finds players by name, and then
gives them the id of whoever typed). RavenNest can't look an account up by Kick id, so
the bot finds it in two ways:

- somebody uses a game command, and RavenBot names their account (`note_sender`);
- a character plays in a Kick town. `idle_points` hands the town's characters to
  `note_characters`, which asks RavenNest about each one when it's new and then every 12 hours
  (every hour for an account without a Twitch login). This sends the game no queries.

Known users are asked about again when they use a command: after 10 minutes if
they aren't linked, after an hour if they are. While RavenNest is down the bot goes by what
it knew, and somebody new has their negative id until it answers.

**Linking** moves everything from the negative id to the Twitch id in one database
transaction (`merge_user` in `database/identity.py`). A crash leaves all of it or nothing
done, and doing it again moves only what was added since.

| Table | On linking |
| --- | --- |
| `user_credits` | added up, with a transaction on each side |
| `user_credit_transaction`, `control_logs`, `exchange_log_entries` | stay as they were written |
| `characters` | move, and with them `user_credit_idle_earn` and `auto_raid_status` |
| `autojoin_refunds`, `autojoin_refund_claims` | move, so the 12-hour limit counts both |
| `exchange_sessions`, `pending_exchange_deliveries`, `reminders`, `loot_records`, `chat_messages` | move |
| `ai_help_user_preferences` | move; of two with the same key the newer stays |
| `ai_help_trusted_users` | the id moves |
| `command_bans` | move; of two bans from the same command the longer stays |
| `users` | the negative row goes |
| `sender_data` | stays: it's what the game is told, by platform |
| `channels.scroll_queue` | keeps the old id, which `current_user_id` follows |

A merge waits while either id holds its credit lock or is in an exchange (`credit_locks.pin`), and
is tried again soon. `add_credits` and `get_user_credits` follow the old id to the new
one. What's kept in memory by user id has to `subscribe` to `UserChange`, as the ban
list, the reminders and `!ask`'s trusted users do.

**Unlinking** gives the Kick user their negative id back, with nothing under it but copies
of the bans. What had moved stays with the Twitch id. After linking to another
Ravenfall account they go on with that one's Twitch id, and only what they got in between
moves there. An account has one Kick login, so a second one that turns up on it (or on its
Twitch login) ends the first one's link. Each change is in `identity_changes`, and the refund
limit counts the claims of every id somebody had in its 12 hours.

**Kick towns** (without `"twitch"` in `platforms`):

- The game gets the real Kick id with platform `kick`, never a negative id or a Twitch one
  (`TownLink.for_game`).
- `sender_data` holds Kick chatters by Kick id. A Kick town doesn't use the Twitch
  rows from before it moved. A name that two chatters go by gives no id, and the game goes by the name.
- Loot isn't tied to a Twitch user by name.
- Owed exchange items are only gifted when the player of that name is that user's character.

## Auto join refunds

In towns with `autojoin_refunds` on in `channels.json` (off by default), auto
joining raids and dungeons is free in effect: the bot notes what each auto join cost
and players claim it back as coins from town stock. The price is the game's
(RavenNest `AutoJoinPrices`): a raid costs 3 × combat level, at most 1,500, and a
dungeon 5 × combat level, at most 2,500. The refund is that price whether or not
the player paid it (patrons join free).

**Detection** (`AutoJoinTracker` in `bot/autojoinrefund.py`, one per town, fed by
`RFChannel._track_autojoin` from `process_ravenfall_message`). It only counts, and
never reads names:

- Each event's hand joins are kept by `Recipent.CharacterId` from the replies
  (`join_raid`, `raid_scroll_used_joined`, `join_raid_from_tower`; `dungeon_joined`,
  `dungeon_scroll_used_joined`, `dungeon_join_from_tower`). An event's opening
  announcement (`raid_start*`, `dungeon_spawned`, `dungeon_available_code`) starts a
  new set, keeping joins of the last 15 s: a scroll user's reply comes just before
  the announcement.
- Any auto join message (`raid_auto_joined`, `*_auto_joined_count`, or a reply to
  the one player: `auto_raid_joined`, `autojoin_raid_joined_counter`, ...) runs one
  fresh `players` query through `RFChannel.get_players(fresh=True)`. Auto joiners are
  the players in the event (`inraid` / `indungeon`) not in the hand-join set, which
  they then join, so a second message in one event can't count them twice. The game
  sets `indungeon` only when the dungeon starts, so a dungeon's query waits for that
  (`RFChannel.wait_for_dungeon_start`). Hand-join replies get 2 s to arrive after
  the query.
- Since v0.9.8.4a `players` has `AutoJoin.Raid` and `AutoJoin.Dungeon` (`autojoin.raid`,
  `autojoin.dungeon`: joins left, -1 for always, 0 for off), and an auto join takes
  one off. When an event opens the tracker keeps the counters from the town's last
  `players` answer (`RFChannel.cached_players`, which sends nothing). A player not
  in the hand-join set is a sure auto joiner if their counter is -1, went down by one
  since then, or is above 0 with no earlier count (`autojoinrefund.auto_joined`).
  The rest are unsure: 0 with no earlier count (off, or their last one used), an
  unchanged count (the earlier answer may have come after the join), or a game
  without the columns.
- The announced count (names listed, `playerCount`, 1 for a reply) settles the
  unsure ones: they're refunded only if sure and unsure players together fit in it,
  otherwise only the sure ones are. More sure joiners than announced, or no sure
  ones and more unsure than announced, records nothing and logs a warning; fewer
  records those found. An auto join message more than 3 minutes after a start the
  bot saw (or with none, after the bot started mid-event) records nothing.

Each joiner is a row in `autojoin_refunds` (`AutoJoinRefund`), with the Twitch ID
from `Character.twitch_id` (a [user id](#users-on-twitch-and-kick)), or only the character ID until a claim resolves it.

**Claiming** (`bot/cogs/autojoin_refund.py`): `!autorefund` or the
*Claim auto join refund* reward claims in the town the player is in; refunds from
every town pool. `!autorefund balance` shows the unclaimed total and what a claim
now would pay. `!autorefund total` (moderators and admins only) shows the combined
unclaimed balance across all users, leaving out the streamer's helpers
(`helper_source`); `-a` counts every character. `autojoinrefund.claim`, under the user's `credit_locks` lock:

- A player gets at most 50,000,000 coins in any 12 hours (`autojoin_refund_claims`,
  `AutoJoinRefundClaim`). The oldest unclaimed refunds that fit are paid, stopping at
  the first that doesn't fit; a refund is never split.
- `send_coins` pays them. Only after the coins arrive are the claim saved and the
  rows marked. A partial send marks the rows its coins cover. Nothing to claim, not
  in game, short stock or a failed send cancels a redeem (points back).
- The reply includes the raid and dungeon counts, e.g.
  `Sent 50,000,000 coins for 20,000 dungeons. You can claim 12,500,000 more (5,000 dungeons) after 21:30 UTC.`.
  The amount is min(unclaimed, 50M), the time the earliest at which enough of the
  window's claims turn 12 hours old (rounded up to the minute).
- `autojoin_refund_daily_limit` in `channels.json` caps what one town pays out in
  24 hours, to protect its stock (0, the default, is no limit).

Claimed rows and claims older than 30 days are purged hourly; unclaimed rows stay.

## The `!control` translation layer

`bot/gamecommands/` is the pure translation behind a planned
`!control <character> !command args` feature: a chatter makes one of the
streamer's own Ravenfall characters run a game command. The bot builds the
game message itself and sends it through the middleman as RavenBot would,
instead of posting chat as that account. Nothing here sends anything:
`translate(text, ctx)` returns a `GameCommand(identifier, content)` - the
identifier and JSON content of the message, matching what the game's handler
for that identifier deserializes - or raises `CommandRefused` with a short
message for the chatter. The cog that calls it builds the sender with
`get_sender_str(safe=True)` (all permission flags false, so the game's own
streamer-only checks still refuse) and does the sending.

```python
from bot.gamecommands import CommandRefused, TranslateContext, translate

ctx = TranslateContext(owner_characters={"owner", "stock0"}, players_in_town={...})
try:
    command = translate("!train fishing 90", ctx)
    # GameCommand(identifier="task", content={"Task": "Fishing", "Arguments": ["fishing", "90"]})
except CommandRefused as e:
    ...  # reply with str(e)
```

### The allowlist

Every command RavenBot registers (`DefaultTextCommandHandler.cs`), plus ROBot's
`!snowball`, has one entry in `bot/gamecommands/table.py` with an explicit state:

- `ALLOWED` - translated (its handler may still refuse bad arguments).
- `DENIED` - the streamer's decision; refused as "not allowed".
- `UNDECIDED` - denied for now, grouped so the streamer can allow it later.

**To flip a command, change its `state` in `table.py` - that one line.**
Commands whose forms differ (!dungeon, !raid, !arena, !hero, !ravebridge,
!tower, !boat, !shop, !title, !loadout, !big/!small, !show, !weather) carry a
`forms` mapping of "form -> state" instead; those dicts live at the top of
`bot/gamecommands/handlers.py` and each form flips on its own line, so
allowing `!tower all` (say) never touches anything else. `""` is the bare
command, a word is the exact first word after it, and `<arg>`/`<target>` is
"with any arguments". Tests pin every state (`tests/test_game_commands.py`,
including the undecided set), so a flip shows up there first.

### Validation on top of RavenBot

The parsing follows the RavenBot source (each handler cites its
`*Processor.cs`), with deliberate strictness the bot itself does not have:

- Subcommands match the **exact first word**. RavenBot substring-matches some
  (`!dungeon xyz stop` stops the dungeon); here it is refused.
- Item names resolve through `ravenpy.search_item` (score >= 85, as in
  `bot/gifting.py`) and the game receives the canonical `item.name`.
- Player names must match `^[A-Za-z0-9_]{1,25}$` (a leading `@` is dropped).
  `!gift`/`!send` recipients must be in `TranslateContext.owner_characters`.
- Counts are positive ints with caps (levels <= 999, scrolls <= 100, craft
  amounts <= 100k, gifts <= 100k items / 1B coins); `!exp` uses exp scrolls.
- Pass-through commands the game parses itself (!quest, !tower, !boat, the
  gems and pets commands...) only accept plain short words, so no extra
  words can be smuggled into the game's own parsers.

`!control`-era notes: `!exp` deliberately maps to `use_exp_scroll`, not the
live `exp_multiplier` registration (RavenBot registers `!exp` twice and the
multiplier one wins; the policy wants the scroll one). `!inspect <target>`
carries the target in `GameCommand.sender_name`, so the cog builds the sender
for that player (with `safe=True`) instead of the controlled character. Commands
that only produce a RavenBot chat reply (`!help`, `!pubsub`) and the debug-only
`!drop`/`!add` are refused.

### The `!control` cog

`bot/cogs/control.py` (`ControlCog`), logging to `control_logs` in
`database/models.py` (helpers in `database/utils.py`).

- **Usage**: `!control <character> !<game command ...>` (takes `-c`/`--channel`,
  defaulting to the current room).
- **Kill switch (defaults to OFF)**: the switches are saved in the
  `control_switches` table (`scope` is `global` or a channel id) and loaded on
  first use, so they survive restarts. With no saved rows, as on a fresh deploy,
  `!control` is off everywhere until an admin turns it on. If the table can't be
  read, it stays off and tries again on the next use.
  Admins (`UserRole.ADMINISTRATOR`) use `!control enable` / `!control disable`
  (aliases `on`/`off`/`kill`, with `-c` for a specific town or `--all`/`--global`
  and `all`/`global` subcommands for every town) and `!control status`. Turning
  it off globally clears any per-town enables; disabling one town overrides a
  global enable.
- **Blacklist**: admins use `!control block <character>`, `!control unblock
  <character>` and `!control blocked`. Blocked characters are saved in
  `control_blocked_characters` and loaded with the switches, so `!control` stays
  off until both load. A blocked character can't be controlled but can still
  receive gifts from the others.
- **Listing**: anyone can use `!control list` (aliases `!control who`,
  `!controllable`, `-c` for another town). It lists the streamer's characters in
  the town that aren't blocked, each with its character number (`abrokecube #1`,
  1 to 3, the `index` the helper source has for that town). Over 5 names it shows the first 5 and a paste
  link to the full list, like `!uses` and `!loot`; if the upload fails it says
  how many more there are.
- **User bans**: admins use `!control ban <user>`, `!control unban <user>` and
  `!control banned`. These are [command bans](#command-bans) from `control`, so they
  cover `!control list` too, and refused attempts go to `commands.log`, not
  `control_logs`.
- **Target validation**: `<character>` must be one of the streamer's characters
  (`helper_source.characters()` plus `OWNER_TWITCH_USERNAME`) AND present
  in the town (`channel.get_players()`). Both lookups fail closed if unavailable.
  `TranslateContext` is built from those sets plus a safe `SenderData` map for
  `find_user` (`!duel`).
- **Sending and replies**: builds the wire payload with `RavenBotMessageBuilder`
  and `get_sender_str(channel, target, safe=True)` (swapping `target` to
  `GameCommand.sender_name` for `!inspect <player>`), then calls
  `send_ravenfall(..., forward=True)` so RavenBot (or the bot,
  on hosted towns) posts the game's reply without a duplicate bot confirmation. Visual-only commands that emit no reply
  (`observe`, `set_player_scale`) use a short timeout and treat a timeout as
  completed. Refusals reply directly with the `CommandRefused` reason.
- **Limits**: no cooldown. A per-character `asyncio.Lock` makes one character
  run one controlled command at a time.
  `gift_item` and `send_item` also take `gift_lock(channel)` so they serialize
  with the credit system's stock gifts.
- **Audit log**: every allowed and refused invocation (except a banned user's) writes a `ControlLog` row
  with timestamp, town, Twitch user, character, raw text, and either the sent
  identifier/JSON content/sender or the refusal reason.

## Item exchange

`bot/cogs/exchange.py`, logging in `bot/exchange_log.py`.

- `!exchange craft <item> [count]`: the user gifts the recipe's ingredients and gets
  the crafted item. `!exchange uncraft` is the reverse. Only existing, sendable stock is
  given, nothing is crafted. `!exchange <item>` shows the recipe and stock,
  `!exchange cancel` stops and returns what arrived, and `!exchange pending` lists what
  is owed. Admins have `!exchange log <EX-id>` and `!exchange log user <name>`.
- **Fee**: `FEE` (10) credits per command, checked at the start and taken only when
  the user's side has all been delivered or saved for them.
- **Sessions** (`ExchangeRun`) run on the main event loop, where game messages arrive,
  whatever loop the command came in on. `RFChannel.ravenfall_message_listeners` feeds
  them each game message. A gift counts if it's the user's `gift` reply, to any stock
  account in the town (login or display name), for an item still owed.
- **Before the instructions**, the user's inventory is checked with `!count` sent as
  them. These counts are also the baseline for the end, where a gift whose reply was
  lost is counted only if the user's count and the stock both moved.
- **Timer**: `GIFT_WINDOW` (2 minutes) runs only while the user and a stock account
  are in the town and no dungeon is being prepared. `MAX_SESSION` (30 minutes) covers
  everything. Leaving never cancels an exchange.
- **Owed items**: whatever can't be gifted because the user left is saved in
  `pending_exchange_deliveries` and gifted by `deliver_pending` once they're back.
  Sessions still open when the bot stopped are settled by `recover_interrupted` at
  startup. A session that was mid-send is marked `interrupted_sending` for the owner.
- **On Kick** the user is their player by character, not the player with their Kick name. The user is
  checked again before anything is sent, and owed items wait until that same user is back.
- **Logs**: `bot.exchange` writes to `logs/exchange.log`. Lines from a
  `SessionLogAdapter` carry the session ID (`EX-…`, also shown to the user) and are
  saved to `exchange_log_entries` in batches. Sessions older than 60 days are purged
  daily, except ones that still owe something.

## Shared scrolls

The owner's helper characters carry the town's shared scrolls.
`helper_source.scroll_counts` reads the stock: `town` counts the town's characters, and
`total` counts every town's. `GameCog` uses the scrolls with `!ds`, `!rs`, `!fs`,
`!exps` and `!ts` (each also with a `?` prefix). Each one runs the checks in
`bot/helpers/commands.py` (`check_scroll`, `check_exp_scrolls`). What happens then depends on
the town's `helper_commands`:

- `multichat`: sends `?ds`, `?rs`, `?fs`, `?exps <n>` or `?ts` through multichat with user id
  `"0"`. Multichat picks a character in the town that holds the scroll and types the
  game command as it.
- `bot`: `HelperActions.use_scroll` or `use_exp_scrolls` has a helper use it, waits for the
  game's answer, and the bot says how it went unless chat has the answer already. "May have been used" is
  said as such and never tried again.

`!exps` counts only the helpers it can use: those in `bot` towns whose game is up for a `bot`
town, and those in the other towns for a `multichat` one. When some aren't counted yet, it says so.

`!ts` uses a Tower Boss Scroll (`!tower scroll`), which calls back every beaten
tower boss that is still away. No query shows the tower, so `!ts` checks only the
stock and the restart. The game keeps the scroll when no boss is away. In a `multichat` town `!ts`
listens for the game's answer (the `tower_scroll_*` keys and `tower_not_ready`)
for 15 seconds and replies when the scroll was kept or not read. When it was read,
`!ts` says nothing: the game's own announcement says so. It doesn't know which helper read the scroll,
so the same answer to anyone in the town would count.

## Helper commands

`bot/cogs/helpers.py`, only with `HELPER_REGISTRY_ENABLED=1`. `!helper add`, `remove`, `list`,
`join <account> [number] [-c=town]` and `leave <account> [number]` are for admins.

These `?` commands work only in towns with `"helper_commands": "bot"`. In the others multichat
answers them and the bot says nothing, not even that someone may not use them (`available` in
`@command`).

| Command | Who | Does |
| --- | --- | --- |
| `?say [-as:<login>] <!command>` | admins | A helper gives a game command that `!control` allows |
| `?sailall` | admins | Helpers without a training board the ferry |
| `?raidall` | admins | Turns on auto raid for the helpers in combat training |
| `?joinall` | admins | Puts the town's missing helpers back in |
| `?resync` (`?relog`, `?randrelog`) | everyone, once a minute | A random helper leaves and rejoins |
| `?towndesync` | everyone | The town's desync. `?desync` is a character's |

`POST /helpers/command` runs the same ones and `?rs ?ds ?fs ?ts ?exps [n] ?scrolls ?desync` (the
town's) and `?sail <player> <island>`
([architecture.md](architecture.md#helper-endpoints)).

## Scroll queue

Commands are in `bot/cogs/redeem_rf.py`; the queue is in `RFChannel`.

`RFChannel.scroll_queue` is a deque of `QueuedScroll` (`bot/models.py`), saved to
`Channel.scroll_queue` as JSON by `save_scroll_queue` and read back by
`load_scroll_queue`. A Kick redemption's entry has `"platform": "kick"`. Whether its scroll was used
or refunded is saved in the same transaction as the queue (`save_scroll_queue(used=..., refunded=...)`),
and `bot/kick/rewards.py` tells Kick afterwards.

Entry points: the "Queue Dungeon scroll" and "Queue Raid scroll" redeems, and
`queuescroll`. Limits are the constants at the top of `redeem_rf.py`
(`RAID_SCROLL_SIZE` = 2, `DUNGEON_SCROLL_SIZE` = 8, `MAX_QUEUE_SIZE` = 20,
`NON_MOD_MAX_BATCH_SCROLLS` = 99), and credit costs are set in `_queue_scrolls`. The first
scroll into an empty queue with no event running is free. `add_scroll_to_queue` raises `OutOfStockError` when the queue
already holds all the town's stock.

`scroll_queue_routine` runs every second:

1. Skips while `holding_scrolls` or a shutdown is active, during a restart, when a
   restart is about to start, or during an event. It also skips while the game
   doesn't answer the event queries (`events_known`): a game loading a dungeon
   answers none, so the event reads as none then.
2. Checks stock with `helper_source.scroll_counts`. A failed check keeps the queue. An empty
   stock removes the entry, refunds it with `_refund_scroll` and announces that.
3. In a `bot` town, see below. In a `multichat` one, sends `?rs` or `?ds` through multichat with user id `"0"`, then waits for the
   event to start or the game to say a scroll was used (`SCROLL_USE_KEYS`). It gives
   up after `SCROLL_USE_WAIT` (10) seconds once a query sent after the scroll has
   been answered, and otherwise after `SCROLL_USE_MAX_WAIT` (90): the game's reply
   comes late while it loads a dungeon.
4. On success, pops the entry and fulfills the redemption. When only the game's
   message showed the scroll was used, the queue waits `SCROLL_USE_HOLD` (30)
   seconds for the queries to show the event before the next scroll. After
   `MAX_SCROLL_QUEUE_FAILURES` failures in a row it refunds the whole queue through
   `remove_scrolls_from_queue(0)`.

In a town whose helpers the bot commands, step 3 is `HelperActions.use_scroll`, which can take
about 2 minutes. Only this routine waits for it. What comes of it decides about the entry:

| Outcome | The entry |
| --- | --- |
| `USED` | Popped and fulfilled |
| `NONE_LEFT` | Removed and refunded, as for an empty stock |
| `BLOCKED` (no scroll is gone) | Stays. Tried again after `SCROLL_BLOCKED_HOLD` (30) seconds, and counts as one of the failures in a row. Not when nobody was asked because the helpers with a scroll aren't in the game (`absent`): then the queue waits for them, and chat is told once |
| `UNKNOWN` (one may be gone) | Never sent again. The routine waits until the game answers queries, 90 seconds at most. With the event on it was used. If not, or if the game restarts, the entry is removed and refunded, and chat is told that the game didn't say |

`_refund_scroll` cancels the redemption if there is one and returns credits with
`add_credits`.

`!qs refund` calls `RFChannel.refund_user_scrolls`, which removes and refunds every
entry whose `user_id` is the caller. It skips `scroll_in_use`, the head entry the
routine is using at that moment, so the routine's later `popleft` still removes the
correct entry. Free scrolls and channel point redeems have no `user_id`, so this
command never removes them.
