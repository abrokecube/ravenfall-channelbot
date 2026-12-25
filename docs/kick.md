# Kick chat

The bot logs in to the towns' Kick channels, reads their chat and writes in it, like on Twitch: it
runs its `!` and `?` commands, posts announcements and restart notices, and answers `!inspect`,
`!loot` and the tower votes. The game's own commands go through the official RavenBot, which posts as
`@Ravenfall` and works without this bot. See [In a Kick town's chat](#in-a-kick-towns-chat).

It's off unless `KICK_ENABLED=1`. The towns never wait for it.

## Setting it up

1. Log in to kick.com and open Settings → Developer. It doesn't matter much with which account:
   Kick makes an account of its own for the app, with an `@` in front of its name (`@BorkedBot`),
   and posts the bot's messages from that one.
2. Make an app:
   - **Redirect URL**: `http://localhost:17564/kick/callback`
   - **Webhooks**: on, with the URL `https://rf.borkedcube.moe/kick/webhook` (your
     `SITE_PUBLIC_URL` with `/kick/webhook` after it)
   - **Scopes**: read user information, write to chat, read and write channel rewards, subscribe
     to events.
3. Put this in `.env` on the bot's computer:

   ```
   KICK_ENABLED=1
   KICK_CLIENT_ID=<from the app>
   KICK_CLIENT_SECRET=<from the app>
   KICK_REDIRECT_URI=http://localhost:17564/kick/callback
   KICK_BOT_USER_ID=<leave it empty at first, see step 8>
   OWNER_KICK_ID=<your Kick user id>
   ```

   The redirect URL must be exactly the one in the app, letter for letter. It has to be this
   computer (`localhost`), so nobody else can open the login page.

   Reading chat goes through the public site, so `SITE_PUBLIC_URL` and `SITE_PUSH_TOKEN` must be
   set too.
4. In `channels.json`, give each Kick town `"kick"` in its `platforms` and its channel's Kick
   user id: `"kick_user_id": "12345"`. That's a number, not the channel's name. Leave
   `channel_id` as it is.

   If you don't know an id, put any number there and log in (step 6): the page refuses the login
   and says which id it was.
5. Restart **both** the bot and the site (`python -m web`). The site reads `KICK_ENABLED` too.
6. Log in to each town. The bot's log says when a town needs it. **On the bot's computer**, open
   `http://localhost:17564/` and click the town. Kick uses whichever account the browser is logged
   in to, so be logged in as **the town's own channel** (not the bot), or use a private window. The
   bot refuses a login to the wrong account and says so. The page is only there while a town needs a
   login.

   From another computer, forward the port first and then open the same address there:
   `ssh -L 17564:127.0.0.1:17564 <the bot's computer>`
7. Try it: `python -m scripts.kick_say <town> hello`. The message should show up in the town's
   chat, from the app's `@` account. Then type `?ping` in the chat yourself: the bot should answer.
   `logs/kick.log` says `The bot chats in <town> on Kick` once everything works, and what's missing
   while it doesn't.
8. Set `KICK_BOT_USER_ID`. It's the id of the app's `@` account, **not** of the account you made the
   app with. After the bot's first message in a chat `logs/kick.log` has a warning with the right
   line for `.env` (`Put KICK_BOT_USER_ID=... in .env`), also when the setting is wrong. Each message
   of the bot's in that log has the id too: `[town] @BorkedBot (the bot, 145184105): hello`. Until it's
   set the bot recognizes its messages by what Kick answered when it posted them.

A login lasts as long as the bot runs at least once a month: Kick's logins end after 30 days
without use.

## When it doesn't work

| What | Where to look |
| --- | --- |
| Nothing about Kick in the log | `KICK_ENABLED` isn't 1 |
| "Not connecting to Kick: ..." | It names the setting that's missing or wrong |
| "Kick refused the app" | `KICK_CLIENT_ID` or `KICK_CLIENT_SECRET` is wrong |
| Kick's page complains about the redirect | It's not exactly the same in the app and in `.env` |
| "the login page can't use port ..." | Something else uses that port. Change it in the app and in `.env` |
| "No Kick chat in ...: ..." in `kick.log` | It says why. RavenBot does everything there until it's solved |
| "The bot's messages come from the Kick user ..." | `KICK_BOT_USER_ID` is another account's. Copy the line it gives |
| The bot writes but doesn't read | `logs/site.log` for refused webhooks, `logs/kick.log` for the subscription. Is the webhook URL right, and are webhooks switched on in the app? Was the site restarted? Is Cloudflare blocking Kick's requests to `/kick/webhook`? |
| "came more than 60 s late" | The computer's clock is wrong, or Kick is slow |

## In a Kick town's chat

`RFChannel.has_chat` is True for a Kick town while `KickConnection.can_chat` says the bot can take
part in its chat: the town's login works, Kick hasn't refused the bot's last two messages (then not
for 10 minutes), Kick has agreed to send the chat, and the site that passes it on is connected. A site
that's gone for less than a minute changes nothing, since the chat from that time still arrives. If
nothing at all comes from a town, not even three messages the bot posted itself, it counts as not
reading there for 10 minutes. While it's False the town is as it was without the bot: RavenBot posts
everything and the game answers everything.

- **Commands** (`KickEventSource` in `bot/commands/event_sources.py`). Each message is an event with
  the chatter's [user id](commands-and-credits.md#users-on-twitch-and-kick), never their Kick id.
  RavenNest is only asked who somebody is when they use a command. Without an answer from the
  database about who it is, nothing runs. The owner is known by `OWNER_KICK_ID`, the streamer and the
  moderators by what Kick says, nobody by name. The bot's and RavenBot's own messages run nothing.
  Commands typed before the bot started are ignored.
- **Sending** never waits for Kick (`RFChannel.send_chat_message` queues it). Kick has no
  announcements, so those are plain messages. The bot never says anything that starts with a
  command prefix there: the official RavenBot runs commands from every account, this bot's too.
- **What the bot says in RavenBot's place** (combined drops, raids, dungeons, the multiplier): the
  game's message is only kept from RavenBot while the bot can chat. If Kick then doesn't take the
  bot's message, or the chat goes away in between, the bot hands the text to RavenBot, which posts it.
  Not when it may be posted already.
- **What the game answers to the bot's own messages** (gifts from stock, `!control`, `?say`, scrolls,
  `!big`, ...): the official RavenBot isn't given it, so the bot says it, as `@name <answer>` like
  RavenBot on Twitch (`RFChannel.say_game_answer`). Not what is blocked or has an empty translation,
  and not when all helpers join or turn on auto raid, which would hold up chat.
- **`!inspect`** is answered when RavenBot's command for it arrives, not from the chat message: that
  one says who the chatter is in the game. **`!loot`, `!tower close` and `!tower rush stop`** are
  answered from chat. If the chat message hasn't arrived 10 seconds after RavenBot's command, the
  game gets the command after all.
- **Commands of the streamer** (`!town <skill>`, `!dungeon stop`, ...) go straight to the game,
  because the official RavenBot would take them for a viewer's. Then the bot says the
  game's answer in chat, or that it was sent if there is none.
- **A town on Twitch and Kick**: what the bot says goes to both, an answer only to the chat the
  question is in. The game's announcements are only replaced while the bot can write in both.

Different from Twitch: no welcome for somebody's first `!join` (Kick doesn't say it's their first),
and the game's `!autoraid` settings of Kick players aren't restored after a restart.

## Rewards

The bot handles the same channel rewards on Kick as on Twitch: coins, item credits, scrolls, the auto
join refund and lurking. Restarts too, if you make a reward for them.

### Setting them up

1. Set `"channel_points_redeems": true` for the town in `channels.json`, and restart the bot.
2. Look at `data/kick_rewards.yaml`. It has the rewards with their costs (why they are what they are is in the file).
   Change what you like.
3. In the town's Kick chat, as a moderator: `!createrewards` says what it would make, and
   `!createrewards confirm` makes it. Rewards that exist already are left alone.
   `!createreward "<title>" <cost> "<description>"` makes a single one.

The bot goes by a reward's title, so keep it when you edit one on Kick. The cost, the description and
the color are yours to change. Leave "skip request queue" off: the bot can't refund rewards that skip it.
The bot never makes, changes or deletes rewards by itself.

**A reward made by hand on Kick doesn't work.** Kick only lets the app that made a reward accept and
refund it. The bot ignores the others, and says so in chat once per reward. Delete such a reward on
Kick and make it again with `!createreward`.

If the bot says a login "may not manage" the rewards, it was made without the
`channel:rewards:read` and `channel:rewards:write` permissions. Check the app's scopes, stop the bot,
delete the town's row from `kick_auth` in `data.db`, start the bot and log in again (step 6 above).

### What happens to a redemption

Kick tells the bot about each one right away, and the bot also asks for the pending ones 10 seconds
after it starts and every 2 minutes. So those made while the bot was off are handled when it's back. Each is
saved in `kick_redemptions` first, by its id, and handled once however often it's seen.

| When | Then |
| --- | --- |
| It worked | Accepted on Kick |
| It didn't, and nothing was given | Refunded, and the bot says why |
| Only some of the coins arrived | Accepted, and the bot says how many. The owner can send the rest |
| The game didn't say if the coins arrived | **Left pending**, and the bot pings the owner: look if they got them, then accept or reject it in Kick's reward queue |
| It's too old: 5 minutes for restarts, 30 for scrolls, a day for coins and auto join refunds | Refunded. Credits and lurking are never too old |
| The bot stopped in the middle | Credits, lurking, restarts and scrolls that weren't in the queue yet are refunded (credits and the queue are saved together with the redemption, so nothing was given). Coins and auto join refunds are left pending, and the owner is pinged |
| It's a scroll | Stays pending until the scroll is used, also over a restart. Refunded when it's removed from the queue |
| Somebody accepts or refunds it on Kick first | The bot does nothing. A queued scroll that's refunded there leaves the queue |
| Kick doesn't take the bot's answer | Tried 10 times, with longer and longer waits, also after a restart. Then the owner is pinged |
| The bot doesn't know the title | Left alone |

Command bans don't cover rewards, as on Twitch.

### Not tried on the real Kick yet

All of this is only tested against a fake Kick made from its docs:

- whether the app may subscribe to `channel.reward.redemption.updated`, and what its webhook has in it
- whether Kick shows which rewards are the app's (`can_manage`)
- whether asking for a redemption by its id also finds accepted and refunded ones
- whether the bot's own answers come back as webhooks (it's ready for that)
- what Kick answers when a login lacks the permission

To try it: redeem the cheapest one (`Lurking!`) and see that it's accepted in Kick's reward queue. Then
redeem coins without playing in the town, and see that the points come back.

## What the real Kick has shown

Tried on 2026-12-24:

- The bot's messages come from the app's own `@` account (`@BorkedBot`, 145184105), and the official
  RavenBot's from `@Ravenfall` (56204107, for `KICK_RAVENBOT_USER_ID`: it's safer than the name).
  `Ravenfall` without the `@` is somebody else.
- The app may subscribe to a channel's chat with its own token, before anybody has logged in.
- Cloudflare lets Kick's webhooks through, and chat arrives in about a second. So do the bot's own
  messages.
- RavenNest links a Kick user to their Twitch login.

Not tried yet, only tested against a fake Kick made from its docs:

- how the bot's commands and announcements do in a real chat
- what Kick answers when it refuses a message because the bot is banned. The bot takes a 403 for that
- how many messages Kick allows. The docs don't say. The bot sends one per 1.1 s in each channel,
  like the official bot
- whether Kick sends a failed webhook again, how often, and with which timestamp (not in the docs)
- what Kick answers when it refuses an old login. The docs only have `{"error": "Invalid request"}`
- which badge types there are besides the ones in the docs (`moderator`, `subscriber`,
  `sub_gifter`), like `vip`

## How it's built

`bot/kick/connection.py` has `KickConnection`, made in `main.py` and kept as `global_ctx.kick` and
`manager.kick`.

- **Ids.** A Kick user id can be the same number as somebody's Twitch id. Received messages
  carry `PlatformId("kick", "123")`, which isn't a string and equals none. A town is always named
  by its own `channel_id`, whatever platform it's on.
- **Logins** (`auth.py`, `login.py`, `store.py`). Posting as the bot needs a login of the town's
  channel, not of the bot. Tokens are in `kick_auth` in `data.db`. They're refreshed ten minutes
  before they expire or when Kick refuses one, once at a time per channel, and both new tokens are
  saved together. Trouble at Kick never throws a login away. Only a 400 or 401 for the refresh token
  asks for a new one, and also then the old one is kept and tried again every hour. Tokens never
  appear in logs or errors, also not in aiosqlite's log of every statement.
- **Sending** (`sending.py`, `text.py`). One queue per channel, at most 50 messages, and none
  older than two minutes. A long text is split at Kick's 500 characters and 2048 bytes. A message is
  only sent again when Kick can't have posted it (too many requests, an old token, no connection).
  After a timeout or a server error the result is `UNKNOWN` and it's left at that. Better a
  message missing than twice.
- **Receiving.** Kick only sends chat to a webhook, one address per app. The site takes it
  (`web/kick.py`), checks Kick's signature and passes it to the bot over the push channel
  (protocol 5 in [architecture.md](architecture.md#the-public-site)). The bot (`receiver.py`)
  handles each event once.
  - Chat older than 60 seconds is dropped, on the site and again in the bot, so a command never
    runs long after it was typed. Other events may be 24 hours late.
  - The site keeps events until the bot says it has them, in memory. Restarting the bot loses
    nothing that's still fresh. Restarting the site loses what the bot didn't have yet. For
    reward redemptions the bot also asks Kick for the open ones
    (`GET /public/v1/channels/rewards/redemptions`).
- **Subscriptions** (`subscriptions.py`). Checked every ten minutes, because Kick ends one after a
  day of failures. Ones the bot doesn't know are left alone. Another event is one more line in
  `WANTED` and a listener (`KickConnection.add_event_listener`).
