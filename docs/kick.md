# Kick chat

The bot can log in to the towns' Kick channels, write in their chat and read it. That's all so
far: **nothing runs commands from Kick chat yet**, and the bot doesn't post its announcements
there. Messages it receives are only written to `logs/kick.log`. On Kick the game's own commands
go through the official RavenBot, which posts as `@Ravenfall` and has nothing to do with this.

It's off unless `KICK_ENABLED=1`. The towns never wait for it.

## Setting it up

1. **Log in to kick.com as the bot's own account** and open Settings → Developer. The account
   that makes the app is, as far as we know, the one its messages are posted as.
2. Make an app:
   - **Redirect URL**: `http://localhost:17564/kick/callback`
   - **Webhooks**: on, with the URL `https://rf.borkedcube.moe/kick/webhook` (your
     `SITE_PUBLIC_URL` with `/kick/webhook` after it)
   - **Scopes**: read user information, write to chat, read and write channel rewards, subscribe
     to events. The rewards aren't used yet, but asking for them now saves another login later.
3. Put this in `.env` on the bot's computer:

   ```
   KICK_ENABLED=1
   KICK_CLIENT_ID=<from the app>
   KICK_CLIENT_SECRET=<from the app>
   KICK_REDIRECT_URI=http://localhost:17564/kick/callback
   KICK_BOT_USER_ID=<the bot account's Kick user id>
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
   chat, from the bot's account. Then type something in the chat yourself: `logs/kick.log` should
   have a line like `[town] You: hello` within a second or two.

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
| The bot writes but doesn't read | `logs/site.log` for refused webhooks, `logs/kick.log` for the subscription. Is the webhook URL right, and are webhooks switched on in the app? Was the site restarted? Is Cloudflare blocking Kick's requests to `/kick/webhook`? |
| "came more than 60 s late" | The computer's clock is wrong, or Kick is slow |

## Not tried on the real Kick yet

Everything is tested against a fake Kick made from its docs. Only the real one can show:

- that messages are posted as the bot's account, and that this is the `KICK_BOT_USER_ID` it sends
- the exact name the official bot has in Kick's messages (`@Ravenfall`, with the `@`?) and its
  user id. Put the id in `KICK_RAVENBOT_USER_ID` once you see it: it's safer than the name
- how many messages Kick allows. The docs don't say. The bot sends one per 1.1 s in each channel,
  like the official bot
- whether Kick sends a failed webhook again, how often, and with which timestamp (not in the docs)
- what Kick answers when it refuses an old login. The docs only have `{"error": "Invalid request"}`
- that the app may subscribe to a channel's chat with its own token, before or after the login
- which badge types there are besides the ones in the docs (`moderator`, `subscriber`,
  `sub_gifter`), like `vip`
- whether Cloudflare lets Kick's requests through

## How it's built

`bot/kick/connection.py` has `KickConnection`, made in `main.py` and kept as `global_ctx.kick`.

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
    nothing that's still fresh. Restarting the site loses what the bot didn't have yet. Whoever
    builds the reward redemptions should also ask Kick for the open ones at each start
    (`GET /public/v1/channels/rewards/redemptions`).
- **Subscriptions** (`subscriptions.py`). Checked every ten minutes, because Kick ends one after a
  day of failures. Ones the bot doesn't know are left alone. Another event is one more line in
  `WANTED` and a listener (`KickConnection.add_event_listener`).
