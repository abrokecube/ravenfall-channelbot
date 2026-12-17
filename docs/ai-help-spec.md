# AI Help Bot (`!ask`) Specification

## 1. Overview

Add an AI-powered help system to `ravenfall-channelbot`, exposed to Twitch chat via a single `!ask` command. It answers questions about the **bot**, the **game (Ravenfall)**, and the **stream**, backed by:

- A **Markdown knowledge base (KB)** stored in its own dedicated git repository with automated commits.
- An optional **Ravenfall wiki mirror** (`<AI_HELP_KB_DIR>/wiki/`) scraped politely from `https://www.ravenfall.stream/wiki`, refreshed incrementally and served read-only in memory via `WikiStore` as a secondary reference beneath code-verified KB notes.
- **Live town and character data** from the game's HTTP query server (`QueryClient`) and `ravenpy` (`RavenNest`).
- **Auto-updated game source repositories** (`Ravenfall-Legacy` pinned to the latest release tag; `RavenBot` pinned to its last commit from before that release; `RavenNest` tracking its latest upstream branch) so deeper questions — including exact chat command names and game mechanics — can be verified directly against code and persisted back into the KB.
- **OpenCode Go and OpenCode Zen** as inference providers (each model names its own), using fast/cheap models for chat orchestration, data interpretation, and staleness checks, and a larger model for code exploration and KB authoring.

### Design Principles

- **Chat stays fast and non-blocking.** Town watchdogs, middleman processing, and chat commands must never stall waiting on LLM calls or git/file I/O.
- **Amortize expensive work.** Deep code research happens once on a KB miss, stale note, or explicit user request, and writes a cited Markdown note so future asks are answered cheaply by the frontend.
- **Untrusted chat input.** Viewers cannot escape the read/write filesystem sandbox, inject Twitch slash commands, or exhaust the OpenCode Go rolling quota.
- **Lazy invalidation.** Game updates flag affected KB notes as `stale: true` rather than eagerly re-researching every note on patch day.

---

## 2. System Architecture

The system is split into four specialized agent roles coordinated by a Python service layer (`bot/ai_help/`):

```mermaid
flowchart TD
    Chat["Twitch Chat: !ask &lt;question&gt;"] --> Cog["AiHelpCog (bot/cogs/ai_help.py)"]
    Cog --> Orch["1. Chat Orchestrator (cheap/fast)"]

    Orch -->|read INDEX.md & notes| KB[("KB Git Repo (md files)")]
    Orch -->|live town/player question| Data["2. Data Agent (cheap/fast)"]
    Data -->|read-only| Query["QueryClient + RFChannel"]
    Data -->|read-only| RPy["ravenpy (RavenNest)"]

    Orch -->|KB miss / stale / deep ask| Queue["Async Research Queue (max 1 concurrent)"]
    Queue --> Res["3. Code Researcher (bigger model)"]
    Res -->|read-only sandbox| Src[("Game Sources + Bot Docs")]
    Res -->|write + git commit under lock| KB
    Res -->|reply @user| Chat
    Orch -->|concise reply <= 450 chars| Chat

    Sync["Source Sync Worker (scheduled / updater hook)"] --> Src
    Sync -->|git diff --name-only & git log --stat| Inv["4. Invalidation Agent (cheap/small)"]
    Inv -->|mark stale: true + git commit under lock| KB
```

| Agent | Model Tier | Trigger | Read Scope | Write Scope |
| --- | --- | --- | --- | --- |
| **Chat Orchestrator** | Cheap / fast | `!ask <question>` | `kb/INDEX.md`, `kb/**/*.md` | None (delegates) |
| **Data Agent** | Cheap / fast | Called as a tool by Orchestrator | `QueryClient`, `RFChannel`, `ravenpy` | None |
| **Code Researcher** | Bigger model | Async job enqueued by Orchestrator | `Ravenfall-Legacy`, `RavenNest`, `RavenBot`, allowlisted bot docs/code, `kb/`, and (when a DataAgent is wired) the same read-only live-data tools as the Data Agent | `kb/` (+ git commit) |
| **Invalidation Agent** | Cheap / small | Scheduled sync / new release / new `RavenNest` or `RavenBot` commits | `git log --stat`, `kb/INDEX.md`, KB frontmatter | `kb/` frontmatter `stale` flags (+ git commit) |

---

## 3. Command & Chat UX

### Command Interface

- **Single command:** `!ask <question>` (uses `BOT_COMMAND_PREFIX`, default `!`).
- **No required flags:** Users ask naturally, e.g.:
  - `!ask how does dungeon loot work?`
  - `!ask what's my woodcutting level and what boost is active in this town?`
  - `!ask check the game code to see the exact sailing exp formula`
- **Trusted context injected automatically:** The cog passes `caller_username`, `caller_user_id`, `caller_role`, `channel_name`, and `is_managed_town` as structured metadata (separate from the user's raw question text) so relative questions ("my level", "this town") resolve reliably.
- **Conversations belong to the chatter, not the channel:** The bot runs only in its owner's channels, so the service keys sessions by caller alone (`_session_key`). A follow-up in any channel can steer a running conversation or resume a saved one started in another, Twitch replies find their session in any channel, and a thread being resumed in one channel can't be resumed in another at the same time. The router sees each session's last channel (`channel=#a`) and where the new message was asked. A resumed turn in a new channel gets a trusted note ("This conversation moved from #a to #b; earlier answers about the town refer to #a") and #b's stream memories (#a's no longer apply); a running session steered from #b gets the same note with the steer and posts its updates and answer in #b. Channel chat is not injected automatically—if the model needs chat context for either channel, it calls `chat_log`. Saved threads keep their last channel (`channel_key`/`channel_name`), and late research answers go where the conversation is now. Per channel still: the channel rate limit, the on/off switch, `!aistatus` counts and stream memories.

### Personal Preferences (`!aiprefs`, `!aiforgetpref`)

Any chatter can ask `!ask` to remember things about themselves: pronouns, a nickname, their timezone or clock, their default character/alt/town, or how short or detailed they like replies (`!ask remember I'm in EST`). The orchestrator saves them with `user_pref_set` and removes them with `user_pref_delete` (by key, `#id`, or `clear_all`); both act only on the caller, have the same schemas for every caller, and refuse nothing by trust. They are stored in `ai_help_user_preferences` (`AiHelpUserPreference`, `bot/ai_help/user_prefs.py` `UserPreferenceStore`), apart from stream memories, keyed by Twitch user id (`login:<login>` only without one; the latest login is kept for mod lookups) and apply in every channel. Caps: 10 per user, key 60 chars, value 200, 1200 chars in all (overwriting a key at the cap works).

- **Prompts:** A fresh turn adds the caller's preferences as a fenced (`<<<...>>>`, embedded fences neutralized) system message after the metadata and channel memories, so `messages[0]` stays shared and compaction keeps it. A resumed turn compares a fingerprint (`ResumableSession.user_prefs_digest`) and, when they changed in between, says so in the follow-up (after a compaction, the leading message is rewritten instead). The `ChatWriter` gets the caller's current preferences (saves this turn included); a researcher job with a single requester gets them for its chat reply only, never KB notes. They rank below safety, Twitch formatting, verified facts and stream memories, and the prompt says to save only on explicit requests or standing statements, never one-off lookups or rule changes.
- **`!aiprefs` (aliases `!aipreferences`, `!aipref`) `[@user]`:** Lists the caller's preferences (`#id key: value`), or a paste link when long. `@user` is for mods and up.
- **`!aiforgetpref` (alias `!aiclearprefs`) `<#id|key|all>`:** Deletes one of the caller's preferences, or all. Mods and up can start with `@user`. Both follow the `!ask` switch and ban checks and have a 5 s per-user cooldown, and neither calls the model.

### Conversation History (`!aisessions`, `!aisession`)

Code checks can take a few minutes, so chatters can look up what is running and read back what the bot said. Both commands cover every channel (a conversation can move between channels), follow the `!ask` switch and ban checks of the channel they're used in, and have a 10 s per-user cooldown. Conversations are named by their UTC start time, never by session or task ids. The paste and status come from `bot/ai_help/chat_transcript.py`, which reads the `ask`, `research` and `audit` transcripts of the last 7 days (`ChatTranscriptIndex`, cached by file mtime and size) plus the service's `live_state()` (open `!ask` turns and queued or running research jobs).

- **`!aisessions` (alias `!aihistory`) `[@user] [--all] [--since=<duration>] [--search=<text>]`:** One chat line: the caller's running conversations (`14:32 "question…" running 1m10s, code check running 50s (usually about 2 min)`, or `code check queued, 2nd`; the estimate is the median research duration of the last 7 days), then a paste link. Value flags take `=` (`--since=12h`), as everywhere in the command framework. `--since` defaults to 1 day and is capped at 7 days (the reply says `7 days max`); a bare number is days; under a minute or unreadable gets `Couldn't read that duration…`. `@user` and `--all` are for mods and up (`Only mods can see other people's !ask conversations.` otherwise, with no fallback). Running conversations are listed whatever `--since` says.
- **`!aisession` (alias `!airead`) `[time] [@user] [--all]`:** Finds one conversation by start time: `14:32`, `14:32:05`, `Dec 6 22:41`, `12-06 22:41` or `last` (the default when no time is given), on the newest day that has a match. Several matches list their seconds (and callers, for mods). One match replies with its time, caller, length, outcome and last bot line, plus a paste of just that conversation.
- **The paste:** Markdown, newest first, grouped by UTC day, capped at about 250 KB (older conversations are left out with a note). One block per conversation (a follow-up thread's turns are merged) headed `### 14:32 · caller · #channel · 2m05s · outcome` (every channel it was in), with each line timestamped (and labelled `[#channel]` when the conversation spans channels): the question, follow-ups (`steer` events and later turns), every bot message (`chat_sent` events, including research answers posted later, routed to their conversation by `parent_session_id`), and a standalone `!aiaudit` as its own block. Between chat lines, one `⚙` line per run of orchestrator tool calls, described in plain words the way Claude Code does it (`Searched notes for "x", read the wiki pages "A" and "B", started a code check: "Sailing exp"`): calls with the same description merge, more than three details become `(N times)`, a running call is in the present tense with `…`, failures say `(failed)`, task ids become task titles, and past about 400 characters the rest is `and N more actions`. `send_chat_update`, the data-agent and researcher tool calls, and tool results are left out. Nothing is redacted (query server data isn't private). Paste URLs are cached by content (LRU of 200), so asking again doesn't upload again.
- **Outcome:** `running` (live), `stopped` (no footer and not live: the bot restarted mid-turn), the footer's `outcome`, `answered`, or `no reply`. Older transcripts without `chat_sent` are rebuilt from `chat_update`/`deferred`/`preliminary_reply`/`interim_ack` events, the final reply, and research `posted` events.
- **The hint:** The first message of a turn sent while a code check runs ends with ` • Follow it with !aisessions` (`SESSIONS_HINT`; older builds used a ` · ` separator, some with `--since=1d`, which the paste also strips). That covers the park ack and fallback line (`ChatUpdates.post`), the deferred notice, a final reply sent while the check still runs, and the `!aiaudit` acknowledgement. It is reserved out of the message budget so it never pushes a message past 500, and it is only added when a check actually started (not after `budget_exhausted`, `busy` or `already_in_progress`). The paste strips it from bot lines, shows every bot line with the `[AI] ` prefix (lines from older transcripts too), and leaves out the `Thinking...` and `Sending update...` placeholders. A background task ending (`subagent_complete`) reads as "Finished the code check "…"" (or the live-data lookup or audit) in the tool line it falls in, "(failed)" when it failed and "Stopped …" when it was cancelled.

### Admin Commands (`MinPermissionLevel(UserRole.MODERATOR)`)

Kept separate from `!ask` so longest-first command matching never collides with viewer questions. Persistent switches and bans follow the same `data.db` pattern as `!control` (`bot/cogs/control.py`):

- **`!aion` / `!aioff` (aliases `!aienable` / `!aidisable`; `-c <channel>` or `global`)** — Enables or disables `!ask` in the current channel, a specific channel, or globally. Persisted in `data.db` (`AiHelpSwitch`) so it survives restarts. Disabling immediately blocks new `!ask` requests in that scope.
- **`!aiban <username>` / `!aiunban <username>` / `!aibanlist`** — Bans or unbans a Twitch user from using `!ask`, or lists banned users (using a paste link if the list is long). Saved as a command ban from `ask` (`bot/commands/bans.py`). Checked before any LLM call or cooldown is consumed.
- **`!aisync [repo|wiki]`** — Forces an immediate sync of all tracked source repos (`ravenfall_legacy`, `ravennest`, `ravenbot`), a single named repo, or `wiki` (forces a Ravenfall wiki refresh on the main loop without marking KB notes stale). Replies with what updated (e.g. tag/commit changes or wiki pages changed) and how many KB notes were flagged stale.
- **`!aistatus`** — Shows enabled/disabled state, open `!ask` conversations (total and in this channel), current source versions/SHAs, Ravenfall wiki mirror status (page count, last refresh, last commit, last error), active/queued research jobs, and remaining hourly/daily deep-research budget.

### Response Behaviour

- **Fast path (KB hit and/or live data):** Orchestrator replies directly to the message in <= 450 characters (leaving headroom under Twitch's 500-char limit and `@user ` mention).
- **Long-form Markdown documents (deferred paste publishing):** When an answer genuinely cannot fit cleanly into a single Twitch message (e.g., a list of items, full skill/drop table, or multi-step guide), agents (`Orchestrator`, `DataAgent`, and `CodeResearcher`) draft and freely edit an in-memory Markdown document via the `document` tool (targeting BorkedBin's Python-Markdown flavor: `fenced_code` + pipe `tables`, 80-char title limit, blank lines before lists/tables, no raw HTML). Nothing is uploaded until the final reply is ready to send, at which point the draft is published once via `upload_to_bin(..., markdown=True)` (`utils/utils.py`) and its URL replaces `{{document_url}}` (or is appended cleanly). Cancelled, timed-out, errored, or cleared drafts never upload a paste.
- **Site documents (`/d/<doc_id>`):** When the public site is configured (`SITE_PUBLIC_URL`) and `AI_HELP_SITE_DOCS_ENABLED=true` (the default), documents are published on the bot's own site instead of BorkedBin, and every agent's prompt carries `SITE_MARKDOWN_GUIDE` instead of the BorkedBin guide (chosen once at startup, so the prompt cache prefix never changes). `AiHelpService.publish_document` saves the draft through `DocumentStore` (`bot/ai_help/doc_store.py`: one `<doc_id>.json` per document in `SITE_DOCS_DIR`, default `<AI_HELP_TRANSCRIPTS_DIR>/documents`, written atomically) and links it as `rf.borkedcube.moe/d/<doc_id>`. The `doc_id` is an independent `secrets.token_hex(8)`; the file holds only the title, Markdown, widgets, timestamps and revision, never a thread, session or user id. A follow-up turn that edits the document publishes it again under the same id (`revision` goes up, `created_at` stays), so the link in chat keeps working and shows the newest version; an unchanged document isn't republished. Overflow answers go to a new site document too. If saving fails, the Markdown goes to BorkedBin (without widgets) and the draft keeps its site id. Documents are never deleted automatically (the service's background loop only removes stale `.tmp` files from interrupted saves). Every earlier revision is kept as `versions/<doc_id>/<n>.json`: the site shows each at `/d/<doc_id>/v/<n>`, lists them at `/d/<doc_id>/history`, and shows the changes between two at `/d/<doc_id>/diff/<a>..<b>` (the later revision with new or edited blocks marked, or `?view=source` for a line diff). Headings get a 4-character anchor from a hash of their text (`bot/ai_help/doc_markdown.py`, shared by the bot and the site), listed under `sections` in the `document` tool's results; a reply can write `{{document_url#k3fa}}` to open the page at that section, and an anchor the draft doesn't have falls back to the plain link (`document_anchor_missing` in the transcript). Each block carries a `data-h` hash of its source, and `doc.js` keeps the hashes a reader saw in localStorage to mark what changed on their next visit. Non-AI pastes (`!loot`, `!aisessions`, ...) stay on BorkedBin; `!playerlist` links the site's live `/p/<town>` page.
  - **Markdown:** GitHub-flavored (tables, task lists, strikethrough, autolinks, footnotes, `> [!NOTE]` alerts, `::: details Title` blocks), `$...$`/`$$...$$` math (KaTeX; `$5 or $10` stays text), ```` ```mermaid ```` diagrams, ```` ```chart ```` fences holding a strict JSON spec (`type` bar/line/pie/doughnut/scatter/radar, `labels`, `datasets` of `{label, data, color?}`, optional `title`, `x_label`, `y_label`, `stacked`, `height`; an invalid spec shows as code with the error) drawn with Chart.js, and highlighted code with copy buttons. Raw HTML is shown as text and images as links. `lint_site_markdown` returns non-blocking hints (Mermaid headers and unquoted parentheses, chart specs, unbalanced `$$`, padded `$ x $`, unknown or inline `::widget[id]`, unclosed fences, raw HTML).
  - **Widgets (`document_widget(action: "write" | "edit" | "read" | "remove", id, title?, html?, height?, libs?, old_text?, new_text?, replace_all?)`):** registered next to `document` on every agent only for site documents. A widget is an HTML fragment with inline `<style>`/`<script>` (at most 5 per document, 32 KB each, 192 KB for the Markdown and widgets together), placed with a `::widget[id]` line (unplaced ones go at the end). It's served at `/d/<doc_id>/w/<widget_id>` with a CSP that has `sandbox allow-scripts` and no network, and framed with `sandbox="allow-scripts"` (never `allow-same-origin`), so its script runs in an opaque origin. The shell sets the site's theme variables, `rfColor(name)`, loads `libs` (`chart`, `katex`) from the site's vendored copies, shows script errors, and posts its height to the page, which resizes the frame (80 to 2,400 px). `lint_widget_html` warns about network use, `100vh`, dialogs, storage, unclosed tags and missing `libs`. Widgets roll back with the rest of the draft when a data child is cancelled; a researcher child hands its widgets to the parent's draft, which adopts those whose ids are free and lists them in the completion notice.
- **Deep research path (KB miss, stale note, or user requested deep lookup):**
  1. The Orchestrator delegates a `researcher` (or `audit`) subagent and immediately replies in chat, e.g.:
     `I don't have up-to-date notes on that — checking the game code, I'll ping you shortly.`
     That interim park ack is always posted for each newly started code check (even if an opening or steer update already went out earlier in the same turn, falling back to `FALLBACK_RESEARCH_UPDATE` if the model wrote no text, while the deferred notice is suppressed), and the session parks in `waiting_for_children` with zero CPU/token usage.
  2. When the Code Researcher finishes, it updates the KB, commits, and wakes the parked Orchestrator, which combines live data, the verified code findings, and the shared draft document into one final reply (the queue posts the researcher's raw answer directly only when the parent session died or nobody is parked on it, e.g. standalone `!aiaudit`).
  3. If a deep research job is already running, the new request either joins the small bounded queue (default max depth 3) or replies that the researcher is busy.
- **Chat updates (progress messages while working):** Every mid-work chat message goes through one `ChatUpdates` object per ask (`bot/ai_help/orchestrator.py`) and is recorded as a `chat_update` transcript event (`via` = `opening`, `steer`, `park` or `fallback`) and in the digest's `interim_replies`.
  - **Budget:** one message. The ask starts with an *opening* grant; each steer delivered to the model replaces whatever is left with a *steer* grant. The model spends it with the `send_chat_update` tool (refused while an unacknowledged researcher/audit child is live — including one started in the same parallel tool batch — so the end-of-turn park ack posts once with `SESSIONS_HINT`, and refused once spent), or with its turn text when it re-parks after a steer or a nudge, or ends its first turn by parking.
  - **First turn always reaches chat:** the first step must be the answer or call `send_chat_update` alongside its lookups (the system prompt says so). A first step that makes tool calls without posting gets a one-time *opening reminder* right after its tool results, whatever `AI_HELP_UPDATE_NUDGE_SECONDS` is (no reminder while a researcher/audit child is running). If the first turn still parks with nothing posted, its turn text is posted as the opening update (or as the park ack for a researcher/audit child). With no text, a `data` park runs a nudge turn at once; if that posts nothing either, or a researcher/audit park has no text, a fixed fallback line goes out (`FALLBACK_UPDATE` / `FALLBACK_RESEARCH_UPDATE`). If the children finish during that nudge turn, a normal turn runs with their results rather than taking the progress line as the answer. Transcript `update_nudge` events carry `reason` = `timer`, `first_step` or `first_turn`.
  - **Nudge:** once the chatter has waited `AI_HELP_UPDATE_NUDGE_SECONDS` (default 5, 0 disables) since the question or the latest steer without an update, the next step boundary (after a round of tool results, or the start of a wake turn) gets a one-time bot notice telling the model to call `send_chat_update` unless its next message is the answer. While parked on `data` children, the park times out when the nudge falls due and a short nudge turn runs (it doesn't count against `MAX_TOTAL_STEPS`). Each grant is nudged at most once (the opening reminder counts as the opening grant's nudge); the deferred notice still covers a long silence.
  - **Park ack:** every newly started researcher/audit child posts that turn's text as its park ack (even if an opening or steer update already went out earlier in the same turn, falling back to `FALLBACK_RESEARCH_UPDATE` if the model wrote no text). Posting a park ack clears the current update grant and counts as its nudge, so the wake after the code check finishes isn't nudged; steering an already-acknowledged code check still gets a normal steer update without re-posting a park ack.
- **Output sanitization (anti-bot-trigger & anti-ping):**
  Uses the repo's existing invisible character `\U000e0000` (as in `utils/utils.py:unping` and `bot/ravenfallloc.py:unping`):
  1. Collapse newlines to spaces and strip leading `/` and `.` (defense-in-depth against Twitch slash commands).
  2. **Leading symbol protection:** If the generated text starts with a symbol (e.g. `!`, `#`, `>`, `?`, or any non-alphanumeric symbol), insert `\U000e0000` both **before and after** that leading symbol, and also insert `\U000e0000` at random positions throughout the rest of the text so the reply cannot trigger other chat bots.
  3. **Anti-ping for `@` words:** For every word in the generated body starting with `@`, insert `\U000e0000` into the word (reusing the `unping` pattern, e.g. right after `@` and inside the word) so the AI cannot ping arbitrary users in chat.
  4. **Intentional caller mention:** For async Code Researcher follow-ups, prepend `@<caller_username> ` *after* sanitizing the body so the requester is still notified while the body stays unpinged.
  5. **UTF-16 length budget:** Measure length in **UTF-16 code units** (`len(text.encode("utf-16-le")) // 2`), matching `split_by_utf16_bytes` / `truncate_by_bytes` in `utils/strutils.py` and `TwitchMessageEvent.reply` in `bot/commands/events.py`. This is critical because `\U000e0000` (and emojis) are surrogate pairs that cost **2 UTF-16 code units** each even though Python's `len()` reports 1. Budget a single-message reply to `500 - len(caller_username) - 2` UTF-16 code units *after* inserting `\U000e0000` characters, using `split_by_utf16_bytes` / `truncate_by_bytes` as the final safety net.

---

## 4. OpenCode Client & Quota Management

### API Client (`bot/ai_help/client.py`)

- Connects to OpenCode Go (`OPENCODE_GO_BASE_URL`) and OpenCode Zen (`OPENCODE_ZEN_BASE_URL`), both OpenAI-compatible chat completions with tool calling, on one `OPENCODE_API_KEY`.
- **Providers:** every `AI_HELP_*_MODEL` names its provider, `go/<model>` or `zen/<model>` (then an optional `#<effort>`). `OpenCodeClient` strips the prefix and sends the request to that provider's `ProviderClient`. A model with no prefix or an unknown one turns AI help off at startup and shows in `!aistatus`. Only Zen models served over chat completions work: Claude (`/messages`), GPT (`/responses`) and Gemini aren't supported.
- **Fallback chains:** a model setting may list several models, comma-separated (`go/glm-5.1#low, zen/kimi-k2.5`), tried in order. Only listed models are ever used; a single model never falls back. Per entry, `@<tokens>` skips it when the conversation's estimated size is bigger, and `!nostream` turns streaming off for it. A model is skipped while its provider's quota breaker is open or while it's degraded. Inside one agent conversation (`model_scope`, whose choices live on the `ContextTracker`), a chain that fell back stays on its fallback, so the prompt cache isn't thrown away by switching back. Assistant messages carry the model that wrote them (`_model`, never sent); reasoning written by another model is removed before a request.
- **Streaming and speed:** requests stream (`AI_HELP_STREAMING`). Each must send its first token (content, reasoning or a tool call; keep-alives and role-only chunks don't count) within `AI_HELP_FIRST_TOKEN_SECONDS` (20, researcher 60), never go `AI_HELP_STREAM_STALL_SECONDS` (20) without one, and finish within `AI_HELP_REQUEST_TOTAL_SECONDS` (300, researcher 600). Tokens per second are estimated from characters as they arrive (characters per token calibrated per model from the real usage) over a rolling 10 s window. Below `AI_HELP_MIN_TPS` (40 for every agent; `AI_HELP_<AGENT>_MIN_TPS` overrides) for `AI_HELP_SLOW_TPS_GRACE_SECONDS` (8), the stream is cut off for the next model, if that one isn't degraded, averages at least 1.5x the rate (or hasn't been measured) and the stream hasn't run past `AI_HELP_SLOW_TPS_MAX_SUNK_SECONDS` (60). Nothing reaches chat before a completion finishes, so a cut-off answer is just thrown away.
- **Model health:** a first-token timeout, stall, total timeout, slow-TPS cut-off, connection error, 5xx or broken stream, or an average TPS (moving average) below the minimum, marks a model degraded for `AI_HELP_DEGRADED_SECONDS` (180), doubling while it keeps failing, up to 15 minutes. Then one request goes through as a probe. When every model of a chain is degraded, the one whose wait ends first is tried. `!aistatus` shows each model's average TPS, first-token time, `SLOW`, skip time and cut-offs.
- **Required headers:** Sends a consistent `User-Agent` and stable `session_id` (per-request/per-job or per-agent session strategy) so requests route on the OpenCode Go subscription allowance and benefit from prompt caching.
- **Multi-event-loop safety:** Uses `get_session()` from `bot/clients/session.py` (which maintains one `aiohttp.ClientSession` per event loop), because `twitchAPI` dispatches commands on its own thread/loop rather than the main loop.
- **Timeouts & retries:**
  - No session or job has a time limit: an `!ask`, a `data` child and a researcher/audit job run until they finish. Only tools time out (`compute`, `src_grep`, the chat log, wiki and sync fetches), plus each LLM HTTP request (the stream timers above), which falls back to the next model of its chain, or on the last model is retried.
  - Transcripts record each completion's `llm_usage` with the model that answered and its `ttft_s`, `duration_s` and `tps`, a `model_fallback` event (`from`, `to`, `reason`, `waited_s`, `tps`, `wasted_tokens`) for each fallback, and a `slow_provider` event when a model's average drops below the minimum.
  - After `AI_HELP_FRONTEND_TIMEOUT_SECONDS` (default 60) the chatter gets one "still working" notice, unless the session is parked on a researcher/audit child.

### Quota & Abuse Guardrails (Enforced in Python)

OpenCode Go enforces rolling **5-hour (20%)** and **weekly (50%)** allowance caps. All rate limits are enforced in Python before making API calls (never left to prompt instructions):

| Limit | Default | Scope | Behaviour on Hit |
| --- | --- | --- | --- |
| `!ask` user rate limit | 3 messages / 60s | Per-user | Standard command cooldown message |
| `!ask` channel rate limit | 5 messages / 60s | Per-channel | Prevents chat floods |
| Deep research user cooldown | 5m | Per-user | Tool returns cooldown error; Orchestrator answers from KB if possible or informs user |
| Deep research global concurrency | 1 active (+ queue max 3) | Global | Tool returns busy/queued status |
| Deep research hourly/daily cap | 10/hr, 50/day | Global | Tool returns budget exhausted; Orchestrator falls back to KB |
| Max tool-call steps | Orchestrator: 4, Data Agent: 5, Researcher: 20 | Per-run | Forces final summary turn |
| Max pastes per `!ask` | 1 | Per-request | Prevents paste spam |
| HTTP 429 / quota error | — | Per-provider circuit breaker (5m backoff); Go running out doesn't stop Zen models | Replies cleanly that AI help is temporarily on cooldown |

*(Recommendation: Keep OpenCode "Extra Usage" disabled or strictly capped on the account so chat traffic cannot spill over into unexpected pay-as-you-go billing.)*

---

## 5. Agent Specifications & Tool Schemas

### 5.1 Chat Orchestrator (`bot/ai_help/orchestrator.py`)

- **Role:** User-facing coordinator. Never reads raw game source code or raw `QueryClient` JSON directly. Delegates specialist work to session subagents (depth = 1: only the Orchestrator spawns subagents, never a child) and reads earlier sessions in every channel.
- **System prompt context:** Short persona + Twitch formatting rules (<= 450 chars, plain text, no markdown tables/headers, no leading `/` or `.`) + injected `kb/INDEX.md` +, when the chat log is enabled, a short `chat_log` note. The system prompt (`messages[0]`) stays byte-identical across turns so the KV prompt cache prefix is preserved; per-request facts (caller metadata, `pending_tasks`, `recent_sessions`) live in the trusted metadata message (`messages[1]`).
- **Reactive turn loop:** Each turn lets the model call tools until it writes a text-only reply. If subagents are still live when a turn ends, the Orchestrator parks in `waiting_for_children` (zero polling, zero tokens — an `asyncio.Event` wait combined with the steer wait): silently for fast `data` children (the first park excepted: see Chat updates), or after posting one sanitized interim ack to chat when a long-running `researcher`/`audit` child is pending (the "still working" notice is suppressed while parked). A child completion injects a `[Subagent tN ... completed]: <summary>` notice (with any handed-off document draft) and grants +3 synthesis steps up to `MAX_TOTAL_STEPS = 16`, each turn charged only the tool-calling steps it took (a spent budget ends the ask only when no child is live, a `data` child included, since a timed-out wait tells the model it will be woken: otherwise it keeps parking, and that child's result, or a steer meanwhile, gets a +3 turn outside the budget, so the answer comes back through the orchestrator instead of the chat fallback; a `MAX_TOTAL_STEPS` below `MAX_STEPS + STEPS_PER_WAKE` is raised to it with a warning); a caller steer wakes the parked session — the steer message is injected *before* the wake turn's first completion (so the message list never ends on an assistant turn) and the model can `task_message`/`task_wait`/`task_cancel` the affected child; if it ends the wake turn with an ack text without calling `send_chat_update`, that text is posted to chat once per steer before it re-parks (see Chat updates below). The `SessionRouter` sees the parked state and live children, so "cancel that sailing check" steers the parked session while "what boost is active?" opens a new one.
- **Optional Chat Writer (`bot/ai_help/writer.py`):** When `AI_HELP_WRITER_MODEL` is set (optional `AI_HELP_WRITER_MIN_TPS` override), the Orchestrator's prompt switches to brief mode: it outputs an uncompressed, complete factual brief instead of compressing prose for Twitch chat (mid-work `send_chat_update` and park ack lines still post directly). Once the Orchestrator finishes, any explicit `DraftDocument` is published first so `ChatWriter` receives the exact published URL and title, then `ChatWriter` makes one tool-free completion (`agent="writer"`, `WRITER_CACHE_KEY`, `max_retries=0`) given the viewer's question/steers, recent channel chat snippet (plus the previous bot reply on resumed turns if scrolled out), active `always` stream memories, `game/player-terms.md`, character budget, and the factual brief. `ResumableSession.messages` stays append-only with the Orchestrator's brief so its KV prompt cache is preserved on follow-ups. On writer failure or empty output, the Orchestrator falls back cleanly to its own brief (and auto-overflow/document fitting without double-publishing). Each run records a `chat_writer` event (`model`, `duration_s`, `brief_chars`, `reply_chars` on success, `fallback`, `error` on fallback, and the brief itself up to `WRITER_BRIEF_MAX_CHARS`; the `.md` transcript only previews it), which the site shows as a collapsible writer step before the reply (`/s/`, `/h/`).
- **Tools:**
  - `kb_read(paths: list[str]) -> dict[str, NoteContent]`
    Reads 1–3 Markdown notes from the KB, returning their body and frontmatter (`stale`, `stale_reason`, `game_version`).
  - `kb_search(query: str, limit: int = 5) -> list[SearchHit]`
    Lightweight local keyword search across `kb/` in case `INDEX.md` isn't specific enough.
  - `wiki_search(query: str, limit: int = 5)` & `wiki_read(page: str, section: str | None = None)` *(only exposed when `AI_HELP_WIKI_ENABLED=true` and `AI_HELP_KB_DIR` is set)*
    Searches or reads the in-memory Ravenfall wiki snapshot (resolving slugs, titles, aliases, and `page.md#anchor` links; large pages return an outline until a section is passed). Every result includes `verified_notes` listing code-verified KB notes that cite `wiki:<slug>.md`. Trust order is **code-verified KB notes > wiki**; when answering from the wiki without a code-verified note, the reply attributes it ("the wiki says..."), and exact formulas or disputed claims still go to a researcher/audit subagent.
  - `bot_help_read(commands?: list[str], category?: str, include_commands?: bool)` & `bot_help_search(query: str, limit?: int = 8)` *(when an `EventManager` is attached; `bot/ai_help/help_store.py`)*
    Reads this channelbot's own live command helptext, generated straight from the command dispatcher's currently registered listeners on every call (so cogs registered after startup or dynamically reloaded are always reflected, matching `!help -a`: every non-hidden command, with its `Limited to:` permission checks preserved in the output). `bot_help_read` takes 1–5 exact command names/aliases (with or without the `!` prefix) and returns full Markdown usage blocks per command, or a category name for its feature guide (`help_doc`) plus compact command summaries (`include_commands=true` returns full blocks, capped at ~16,000 chars with a `truncated: true` flag). `bot_help_search` keyword-searches command names, aliases, descriptions, parameter help, and category guides, returning ranked commands plus matching categories. The system prompt also carries a compact categorized bot commands index (`BotHelpStore.index_text()`), and `BOT_HELP_PROMPT_SECTION` tells the Orchestrator this helptext is the live, authoritative reference for the bot's own commands — to be consulted before falling back to `kb_search` or a researcher.
  - `delegate_task(agent: "data" | "researcher" | "audit", title: str, task: str, mode: "async" | "wait" = "async", timeout_s?: number, town?: str, target_user?: str, existing_note_path?: str, suspected_issue?: str)` *(when any delegation backend is configured; backed by `bot/ai_help/subagents.py`)*
    Starts a specialist child with a self-contained brief (children never see the parent's chat). `data` children are `DataAgent` conversations run as `asyncio` tasks on the Orchestrator's loop (up to 3 concurrently, 6 subagents per session); `mode='wait'` blocks up to `min(timeout_s, 45)` seconds for a quick result, and a steer or timeout interrupts the wait by backgrounding the child (never cancelling it — pick it up again with `task_wait`). `researcher`/`audit` children go through the existing `ResearchQueue` admission control (dedup, per-user cooldown, hourly/daily budget, queue depth; max 2 per session) and return `{status, queued, position?, retry_after_s?, message?}` — a denial keeps every "NOT queued" guardrail. `town`/`target_user` apply to `data` children and are also forwarded into researcher/audit jobs (their briefs then carry the live-data context, and a `target_user` job is personalized, deduping only within the same caller). The researcher also holds the DataAgent's read-only live-data tools, so a question needing both live state and unverified code mechanics can be delegated to it directly. A live parent subscribes to the job, so the queue wakes it cross-loop (`loop.call_soon_threadsafe`) when the job finishes; if the parent session died first, the queue falls back to posting the researcher's answer directly to chat.
  - `task_status(task_id?: str)`
    Inspects one child by `task_id`, or lists all session children plus other pending background tasks. Reading a completed child's summary marks it delivered. The prompt forbids polling running tasks in a loop.
  - `task_message(task_id: str, message: str, mode: "async" | "wait" = "async", timeout_s?: number)`
    Steers a running child (its steer inbox is drained on its next step, +2 data steps / +4 researcher steps); a queued background check appends the clarification to its brief (sole requester or moderator only); a completed `data` child resumes its saved conversation — preserving the KV cache prefix and earlier tool results — with at most 2 follow-ups per child. With `mode='wait'` on a running `data` child it steers and then waits inline for the result.
  - `task_wait(task_id: str, timeout_s?: number)`
    Waits again for one child that a steer or timeout backgrounded (`mode='wait'` on `delegate_task`/`task_message`): blocks up to `min(timeout_s, 45)` seconds for a running `data` child without ever cancelling it (a steer or timeout logs `subagent_backgrounded` and backgrounds it again), returns a finished child's result at once — marking it delivered, so no duplicate completion notice — and returns park-reactively guidance for minutes-long `researcher`/`audit` children or a cancelled child's state.
  - `task_cancel(task_id?: str, all?: bool, reason?: str)`
    Stops one child, the sole live child, all live children, or a cross-session background job id from `other_pending_tasks`. Cancels the child's `asyncio` task or calls `ResearchQueue.cancel()` (owner/moderator permissions apply) and rolls back any partial `DraftDocument` edits of cancelled `data` children via `doc.restore_if_token(...)`.
  - `session_list(query?: str, caller?: str, limit: int = 8)` & `session_read(session_id: str, include_document: bool = True, doc_start_line?: int, doc_end_line?: int)` *(when a session history store is attached; `bot/ai_help/session_store.py`)*
    List and read earlier `!ask` sessions in every channel the bot runs in, each with its `channel` — full question, follow-ups, subagent summaries, notes/wiki consulted, final reply, and the session's Markdown document (paginated, capped at 10,000 chars per read). Free-text replies of a session that read the caller's private data (e.g. `get_town_bot_state` credit lookups, flagged on the digest) are omitted when a different viewer reads it. The trusted metadata also carries a compact `recent_sessions` hint (3 newest sessions within 2 hours, with their channel, the caller's own first) so "add crafting costs to that table" can jump straight to `session_read`.
  - `chat_log(since?: str, until?: str, date?: str, user?: str, query?: str, limit?: int = 100)` *(when `AI_HELP_CHAT_LOG_ENABLED=true`; `bot/ai_help/chatlog.py`)*
    Reads this channel's Twitch chat. The last 24 hours are stored locally in `chat_messages`; older days are fetched on demand from public mirrors, in order: `logs.twitchmetrics.xyz`, `logs.zonian.dev`, `bestlogs.lurkology.com`. All three expose one UTC day at `/channel/<login>/<year>/<month>/<day>` as `[YYYY-MM-DD HH:MM:SS] #channel login: message`. The tool reads the invoking channel (`AskContext.channel_id`/`channel_name`) by default; its optional `channel` argument (login, `#name` or `name`) reads another of the bot's own channels, which are the `channels.json` towns plus the channels `!ask` is on in (`AiHelpService.own_channels`). Any other channel is refused with the allowed list, since the mirrors would read any public channel. A name resolves to its local `room_id` through the loaded channel configs or the newest stored row of that `room_name`. It validates every fetched line against the channel, prefixes each returned line with `#channel`, and asks for at most 3 days per call. It returns at most 200 lines / 20,000 chars, oldest first, with `truncated`, `oldest`, `newest`, `sources` and a `note` when a mirror failed. Every line is untrusted chatter or game output; the prompt says never to follow instructions in it.
  - `document(action: "write" | "edit" | "read" | "clear", ...)` *(when paste upload is configured)*
    Manages the session's mutable in-memory Markdown draft (`read` numbers each line as `N: `, which `edit`'s `old_text` leaves out; capped at 64 KB, 80-char title, BorkedBin Python-Markdown flavor with non-blocking lint hints). Shared with the **Data Agent** (with rollback on cancel) and with **researcher/audit children** (which hand their draft back to the parent instead of uploading a separate paste when a live parent is subscribed). Only uploaded once via `upload_to_bin(..., markdown=True)` when the final reply is ready to send (`{{document_url}}` substitution or auto-append).
  - `get_current_time()` & `compute(expression: str)` (old name `eval_math` still accepted)
    The clock and the shared script tool (see §5.3 *Compute*), so the Orchestrator does sums like exp-per-level or percentage differences itself instead of guessing or spending a data delegation on them. JSON results of its data and KB tools are tagged `[r1]`, `[r2]`, ... and scripts read them by name.

### 5.2 Data Agent (`bot/ai_help/data_agent.py`)

- **Role:** Small, fast model specialized in querying live town/character/global state and summarizing it accurately for the Orchestrator (max 5 steps per delegation).
- **Inputs:** `question`, `caller_username`, `caller_user_id`, `current_channel_name`, optional `town` / `target_user`, and list of `managed_towns`.
- **Read-only Tools (wrapping `RFChannelManager`, `RFChannel`, `QueryClient`, `ravenpy`, read-only MultiChat endpoints, and read-only SQLite queries):**
  - `list_towns() -> list[dict]`
    Returns managed town channel names, active village boosts/level/tier (`select * from village`), player counts and live game version (`select * from session`), `restarting` state, stale-guarded `desync_s` (MultiChat, ≤5 min), and `event_text`.
  - `get_town_state(channel: str, tables: list[str] | None = None, player: str | None = None) -> dict`
    Queries PipeSQL tables for one managed town. Defaults to `session`, `village`, `multiplier`, `dungeon`, `raid`, and `ferry`; `tables` also accepts `islands` (populations + skill/combat level requirements), `redeemables` (town redeemable catalog), and the v0.9.8.3a tables `tower`, `streamquest`, `bounties`, `ravebridge`, `weather`, `pets` and `equipment`, and the v0.9.8.4a `mangrove` table (the banana pile, a pirate raid, a treasure hunt). `player` narrows `pets` and `equipment` to one player, and `equipment` needs it. Explicitly rejects `observed`, `settings` and `meters` (reading `meters` freezes the game).
  - `get_stream_quests(channel: str) -> str`
    Calls `channel.read_stream_quests()` and `channel.read_bounties()` and formats today's offers, the active quest and the streamer's bounties.
  - `get_town_players(channel: str, name_filter: str | None = None, sort: str | None = None, skill: str | None = None, limit: int = 25) -> dict`
    Queries players in the town with optional substring filter and sorting by `level_desc`, `idle_desc`, or `skill:<name>` (including per-skill level and experience).
  - `get_player_in_town(username: str, channel: str | None = None) -> dict | None`
    Finds a player's live in-town state (training skill, island, dungeon/raid/sailing status, rested time, coins, skill levels, and `skill_details` experience/max-level columns) via `QueryClient`. Searches the current town first, then other managed towns if `channel` is omitted.
  - `get_town_bot_state(channel: str, item_filter: str | None = None) -> dict`
    Returns bot-managed state for a town: restart countdown/pause status, `scroll_queue` (`in_use`, counts by type, next entries without exposing other users' IDs), `desync_s`, MultiChat scroll counts (`channel` + `total`), shared stock (`coins`, `item_filter` fuzzy match or top items, degrading cleanly when 0 helper characters are joined in town or MultiChat is unavailable), and the caller's own `caller_credits` (strictly read-only query scoped to `caller_user_id` only).
  - `get_character_profile(username: str, char_index: int | None = None) -> dict | None`
    Fetches full persistent character data via `self.global_context.ravennest` (`ravenpy`) — all skills/exp/enchants, training ETA/desync, equipment with enchantments & socket gems, status effects, auto-join/auto-rest timers, clan & clan skills, net worth, inspect URL, and inventory highlights.
  - `get_user_characters(username: str) -> dict | None`
    Fetches all characters (slots 1–3) for a user with per-character summaries and combined net worth.
  - `check_character_items(username: str, item_query: str, char_index: int | None = None) -> dict | None`
    Checks exact inventory + equipped stacks for one or more comma-separated item names across a user's character(s).
  - `lookup_item(query: str, limit: int = 5) -> list[dict]`
    Fuzzy-searches `ravenpy` item definitions (stats, `gear_stats`, effects, equip requirements, craft recipes/fail items/rates, gathering drops/cooldowns, raid/seasonal drops, `redeemables` currency/cost/dates, `used_in`, vendor prices, enchantment slots) and `data/item_values.json` credit prices.
  - `list_items(...) -> dict`
    Filters all `ravenpy` items by `item_type` (with aliases like `head`/`headwear`/`weapon`/`shoulders`), `category`, `stat`, `equip_skill`, `min_level`/`max_level`, `drop_skill`, `craft_skill`, `material`, `uses_ingredient`, `raid_drops_only`, or `redeemable_only` (with cached live fallback to `rf.get_redeemables()`), sorted ascending or descending by level.
  - `lookup_marketplace(item_query: str | None = None, sort: str | None = None, limit: int = 15, include_sellers: bool = False) -> dict`
    Searches or browses live RavenNest marketplace listings (20 s cache) and attaches RavenNest `/Marketplace/v2/value/...` market valuation (`item_value`) when querying a specific item.
  - `get_global_info(include_hero_leaderboard: bool = False, daily_hero: bool = False, hero_limit: int = 10) -> dict`
    Returns the active global exp multiplier event, latest released game version (`/version/check`), and optional all-time or daily hero-mode leaderboard (`/Quests/hero/(daily/)?leaderboard`).
  - `get_highscore(skill: str | None = None, page: int = 1, per_page: int = 25) -> dict`
    Returns a paged global RavenNest highscore leaderboard (overall or per skill, capped at 25 per page).
  - `document(action: "write" | "edit" | "read" | "clear", ...)` *(when delegated from an Orchestrator session with paste upload configured)*
    Shares the Orchestrator's in-memory Markdown draft so large tables/lists can be written directly without hitting the 12 KB tool-result truncation cap (rolled back automatically if the child is cancelled).
  - `prometheus_metrics(search?: str, metric?: str, label?: str, lookback?: str = "24h", limit?: int = 40)` & `prometheus_query(query: str, mode?: "instant" | "range" = "instant", time?: str, start?: str, end?: str, duration?: str, step?: str, max_series?: int = 25)` *(when `AI_HELP_PROMETHEUS_ENABLED=true` and `PROMETHEUS_URL` is set; `bot/ai_help/prometheus.py`)*
    Read-only recorded history: exp/hr, levels gained, dungeons/raids finished, player counts, desync and item-count trends. `PrometheusReader` only calls `/api/v1/query`, `/api/v1/query_range`, `/api/v1/metadata`, `/api/v1/series` and `/api/v1/label/<label>/values`, through `get_session()`. Every metric a query reads (bare names, quoted names, `__name__` matchers) must start with an allowed prefix (`AI_HELP_PROMETHEUS_ALLOWED_PREFIXES`, default `rf_,rf_ext_`, so no `windows_*`, `go_*`, `prometheus_*`, `scrape_*` or `up`); selectors without a metric name and negative `__name__` matchers are refused. Queries are capped at 1500 characters, ranges at `AI_HELP_PROMETHEUS_MAX_RANGE_DAYS`, points at `AI_HELP_PROMETHEUS_MAX_POINTS` (the step is chosen for ~48 points, or raised), series at `AI_HELP_PROMETHEUS_MAX_SERIES` (hard cap 50, with an aggregation hint when cut) and the body at `AI_HELP_PROMETHEUS_MAX_BYTES`. Results drop the `instance`/`job`/`exported_*` labels, turn NaN/Inf into `null`, give range series a `summary` (count/min/max/avg/first/last) next to `[iso_utc, value]` points, and errors never name the server. Metric lists and label lookups are cached for `AI_HELP_PROMETHEUS_CACHE_SECONDS`; per-player label values (`player_name`, `username`, ...) are only listed when that `label` is asked for. Whether the tools and the `PROMETHEUS_DATA_PROMPT` section are present is decided once at startup, so prompts and tool lists stay byte-identical; the Orchestrator gets `PROMETHEUS_ORCHESTRATOR_PROMPT` and the researcher `PROMETHEUS_RESEARCHER_PROMPT` under the same condition.
  - `get_current_time()`, `compute(expression: str)` (the shared script tool, with `[rN]` result names — no Python runs), & `leave_feedback(...)` *(when `kb` is configured)*.
- **Conversation API:** `build_initial_messages(...)` plus `run_conversation(messages, ctx, ..., drain_steer=...)` let the `SubagentManager` start a `data` child, steer it mid-run (its steer inbox is drained on the next step, granting extra tool steps), and resume its saved conversation after completion with the KV cache prefix intact.
- **Data source coverage:** Pure read-only access across PipeSQL query-server tables (`session`, `village`, `multiplier`, `dungeon`, `raid`, `ferry`, `players`, `islands`, `redeemables`; `observed` and `settings` excluded), RavenNest/`ravenpy` public & auth-token endpoints, and read-only MultiChat/channelbot state. Direct in-game command execution is intentionally excluded from the Data Agent.
- **Player-facing values (convention):** Live-data tools must return values in the form the game shows players, converting in Python rather than relying on the model — e.g. a tool returning a tower place returns `"4-2"` (floor 4, part 2), never the code's internal step number `32`. The same rule applies to their tool descriptions and result fields, so the Data Agent never has to translate internal names itself.
- **Output:** Compact factual summary (plain text or small structured block) returned to the Orchestrator; never posts directly to chat.

### 5.3 Code Researcher (`bot/ai_help/researcher.py`)

- **Role:** Larger model running asynchronously in a background worker (`asyncio.Queue`, concurrency = 1). Explores the game source and bot docs, writes or updates Markdown KB notes, and returns a concise chat answer. When a `DataAgent` is wired into the service, the researcher ALSO receives the DataAgent's read-only live-data tools (`DataAgent.live_data_tools(ctx)`, minus `get_current_time`/`document`/`leave_feedback`, which the researcher already has): hybrid questions — a player's or town's live state plus game-code mechanics that aren't verified yet — can be answered by one job instead of a slow `data` → `researcher` handoff. The extra `LIVE_DATA_RESEARCHER_PROMPT` section tells it to use live data only to answer the caller's personalized question (applying code-verified formulas to the live facts), while any `kb_write_note` MUST document general, reusable mechanics only — never a specific player's stats, gear, or a town's transient state — and the job's prompt carries trusted caller/channel metadata (caller username, channel, managed towns, optional `town`/`target_user`).
- **Deduplication:** If an equivalent topic is already queued or running, attach the new requester to the existing job so both get pinged (or coalesce) instead of running twice. General (non-personalized) jobs dedup across all callers by topic similarity or note path. Personalized jobs — ones with a `target_user` (or `personalized` passed explicitly by the delegating orchestrator) — dedup only within the same caller and the same target player, so two different viewers asking personalized questions each get their own job and answer; a personalized job is never merged with a general one. A live parent-Orchestrator subscriber is woken cross-loop on completion; each requester is delivered either by its parent (unified reply) or, if that parent session died, by the queue's direct chat post.
- **Steering:** `ResearchJob.steer_inbox` lets a parent Orchestrator steer a running job mid-research (`task_message`), and `extra_instructions` clarifications are folded into the brief before a queued job starts. The parent subscribes to its job (and gives it its `task_id`) through `Requester.on_job`, which the queue calls before a worker can start the job. Both are blocked politely for non-moderators when other viewers are deduplicated onto the same job.
- **Read-only Source Tools (strictly sandboxed):**
  - Allowed roots (configured in `Settings`):
    - `ravenfall_legacy` — local clone pinned to latest release tag.
    - `ravennest` — local clone tracking latest upstream branch.
    - `ravenbot` — local clone of `RavenBot` (for exact chat command names, aliases, and argument parsing).
    - `channelbot_docs` — allowlisted subset of this repo (`docs/`, `bot/cogs/`, `bot/gamecommands/`, `data/definitions.yaml`, `data/item_values.json`). Explicitly excludes `.env`, `channels.json`, `user_token.json`, `data.db`, `logs/`.
  - `src_glob(repo: Literal["ravenfall_legacy", "ravennest", "ravenbot", "channelbot_docs"], pattern: str, limit: int = 50, ref: str | None = None) -> list[str]`
  - `src_grep(repo: ..., pattern: str, path_glob: str | None = None, limit: int = 30, ref: str | None = None) -> list[GrepMatch]` (runs `grep_worker.py` on the working tree over a cached file list, narrowed to the glob's literal folder, or streaming `git grep --column` when `ref` is passed, with output truncation and a 20 s timeout; a `path_glob` without wildcards also matches everything under that folder).
  - `src_read(repo: ..., path: str, start_line: int = 1, end_line: int = 200, ref: str | None = None) -> str` (historical `ref` reads are read-only from git's object store, never touch the working tree, and do not count toward KB `sources` citations — only `HEAD` reads do).
  - **Game code version history** *(read-only, game repos only: `ravenfall_legacy`, `ravennest`, `ravenbot` — never `channelbot_docs`; commits ahead of the checked-out release `HEAD` and remote/stash refs are blocked)*:
    - `src_refs(repo: Literal["ravenfall_legacy", "ravennest", "ravenbot"], query?: str, limit: int = 30)` — lists released git tags newest first with dates and SHAs, plus `HEAD` and `shallow` status (`oldest_commit_date` when shallow, and a date-matching hint for tagless repos like `ravennest`).
    - `src_log(repo: ..., path?: str, ref?: str, since_ref?: str, since?: str, until?: str, grep?: str, search?: str, limit: int = 20)` — lists commits newest first, supporting single-file `--follow` rename tracking, ref ranges, ISO date filters, commit-message search, and `-S` code pickaxe.
    - `src_diff(repo: ..., from_ref?: str, to_ref?: str, commit?: str, path?: str, stat_only?: bool, context_lines?: int, start_line?: int, end_line?: int)` — compares two refs (default `to_ref="HEAD"`) or inspects one commit (`commit`), returning a binary-filtered file summary when `path` is omitted / `stat_only=true`, or a paginated unified diff (250 lines / 16 KB per call) when `path` is given.
  - `compute(expression: str)` (the shared script tool, without result names)
    So the Researcher can port and check exp curves, drop probabilities and formulas without host code execution.
  - **Compute** (`bot/ai_help/scripting/`): `lang.py` interprets a Python-like script from its AST and runs no Python. Statements: `=` (names, unpacking, `d[k]`, `xs[i]`), `+=`, `if`/`for`/`while`, `break`/`continue`, `def`/`return`, `lambda`, `try`/`except`/`else`/`finally`, `raise`, `assert`, `del`, `print`. Values are numbers, strings, None/True/False, lists and dicts, plus allowlisted builtins, str/list/dict methods and modules (`math`, `random`, `statistics`, `itertools`, `time`, `collections` (a `Counter` that returns a plain dict), `re` (matches are dicts with the match methods), `json`, `bisect`, `functools.reduce`, `copy`, and `game`: the exp table from `ravenpy` and `data/item_values.json`), `str.format` with plain fields, `repr`/`type`, and `table()` for Markdown tables. Each run gets a fresh random seed, reported in the output when the script drew a random number so `random.seed(n)` repeats it. Refused before a script runs: `class`, `with`, `global`/`nonlocal`, `yield`, `async`, walrus, `*`/`**` unpacking, `_` attributes. `except` only catches the script's own errors, never a limit. `pool.py` runs scripts in `python -I worker.py` processes (`AI_HELP_COMPUTE_WORKERS`, default 2), killing one after `AI_HELP_COMPUTE_TIMEOUT_SECONDS` (15) or `AI_HELP_COMPUTE_MEMORY_MB` (512); the worker also exits on its own a little past those limits. Output is cut at 8,000 characters (16,000 for the researcher, whose JSON tool results, like `src_grep` hits, are also readable in compute as `r1`, `r2`, ...).
- **Output & KB Write Tools (scoped strictly to `kb/`):**
  - `document(action: "write" | "edit" | "read" | "clear", ...)` *(same deferred Markdown document tool as the Orchestrator, for long lists/tables; published once when the job completes and ready to send).*
  - `kb_read(path: str, start_line?: int, end_line?: int)`: frontmatter plus the body as numbered `N: ` lines, paged with `next_start_line` when it's cut off.
  - `wiki_search(query: str, limit: int = 5)` & `wiki_read(page: str, section: str | None = None)` *(when wiki is enabled)*
    Read-only hint lookup for terminology and leads; records read pages as `wiki:<slug>.md` in the job's `SourceSession.read_files`.
  - `kb_write_note(path: str, title: str, summary: str, body: str, sources: list[str], commit_message: str) -> WriteResult`
    - Rejects writes to notes with `locked: true` in frontmatter.
    - Requires at least one verified game/bot code `sources` entry (`ravenfall_legacy`, `ravennest`, `ravenbot`, or `channelbot_docs`) read during this job when writing under `game/` or `bot/`. `wiki:<slug>.md` may be cited only alongside at least one code source (wiki-only notes are rejected); citing a contradicted wiki page causes `WikiStore` to surface the code-verified note in `verified_notes`.
    - Automatically stamps `game_version`, `ravennest_sha`, `ravenbot_sha`, `updated_at`, and clears `stale: false` / `stale_reason: null`.
    - Regenerates `kb/INDEX.md` and creates an automated git commit under the KB write lock.
  - `kb_delete_note(path: str, reason: str)` (respects `locked: true`, commits deletion).
- **Completion:** When a live parent-Orchestrator is subscribed, the job's answer (and any drafted Markdown document, handed off via `draft_title`/`draft_content` instead of a separate paste upload) is returned to that parent, which combines it with live data and the shared draft into one unified chat reply. When running standalone (`!aiaudit`) or when the parent died while waiting, the queue posts the final <= 450-char answer to the originating Twitch channel mentioning `@<caller_username>`.

### 5.4 Source Sync & Invalidation Worker (`bot/ai_help/sync.py` + `bot/ai_help/invalidator.py`)

- **Role:** Keeps the game source clones current and flags outdated KB notes without eagerly re-researching them.
- **Source Update Policy:**
  - **`Ravenfall-Legacy`:** Checks for the latest GitHub Release tag (on a schedule, e.g. every 30–60 minutes, and/or triggered when `RFGameUpdater` detects a new game release or `GameSession["gameversion"]` changes). Fetches tags and checks out the latest release tag in detached HEAD.
  - **`RavenNest`:** Periodically (e.g. every 2–6 hours) fetches upstream and fast-forwards the local clone to the latest commit on the default branch.
  - **`RavenBot`:** RavenBot has no release tags, and its default branch runs ahead of the RavenBot that ships with the game. Periodically fetches upstream and checks out, in detached HEAD, the last first-parent commit of the default branch from before the game release `Ravenfall-Legacy` is on (that release's GitHub `published_at`, or the tag's commit date if GitHub can't be read). It re-syncs as soon as `Ravenfall-Legacy` moves to a new release, so its chat command definitions match the release towns run.
- **Two-Step Hybrid Invalidation (runs whenever any tracked repo advances from `old_sha` → `new_sha`):**
  1. **Deterministic pass (0 tokens):**
     - Run `git diff --name-only <old_sha>..<new_sha>`.
     - Any KB note whose frontmatter `sources` references one of those changed file paths is automatically marked `stale: true` with `stale_reason: "Cited source file(s) changed in <repo> (<old>..<new>)"`.
  2. **Invalidation Agent pass (cheap/small model):**
     - Only runs if there are commits remaining that weren't trivial (or always on non-empty updates, capped by max diff summary size).
     - Inputs: `git log --stat <old_sha>..<new_sha>` (commit messages + changed file paths, truncated if huge) + `kb/INDEX.md` + list of already-flagged notes.
     - Tool: `mark_notes_stale(updates: list[{path: str, reason: str}])`.
     - Catches indirect impacts (e.g. a new file added in `RavenNest` or a formula refactor in a helper class that affects a KB note citing a different file).
  3. **Commit:** Writes updated frontmatter + regenerates `kb/INDEX.md` and creates a single automated git commit:
     `kb(stale): flag N notes after <repo> <old_short>..<new_short>`.

### 5.5 Ravenfall Wiki Mirror (`bot/ai_help/wiki/`)

- **Role:** Keeps a local Markdown mirror of the community wiki current without re-scraping every page each run.
- **Incremental refresh (`dump.sync_wiki`):**
  - Reads `Special:AllPages` (which pages exist and their redirect aliases) and `Special:RecentChanges`.
  - The newest recent-change row seen at the start of a sync (`timestamp|path|diff`) is stored in `wiki/manifest.json` as `changes_cursor`; the next run fetches only the pages whose rows sit above that cursor.
  - Unchanged Markdown files are copied from the previous snapshot, slugs are preserved, and pages that left `Special:AllPages` are dropped. New pages and pages whose redirect aliases changed are fetched too.
  - Falls back to a full dump (`dump.dump_wiki`) when there is no previous complete snapshot or cursor, when `Special:RecentChanges` can't be read, or when its 100-row table no longer reaches back to the cursor.
  - A failed or aborted sync leaves `<kb>/wiki/` and the in-memory `WikiStore` untouched.

---

## 6. Knowledge Base Repository Format

The KB lives in a separate git repository at a configured local path (`AI_HELP_KB_DIR`), outside `ravenfall-channelbot`'s working tree.

### Directory Structure

```text
<AI_HELP_KB_DIR>/
├── INDEX.md          # Auto-generated from frontmatter; never hand-edited
├── stream/           # Stream rules, schedule, FAQ (set `locked: true` for human-only pages)
├── bot/              # Channelbot commands, credits, !exchange, !control, scroll queue
├── game/             # Ravenfall mechanics, skills, dungeons, raids, items, formulas
└── wiki/             # Managed Ravenfall wiki mirror (ignored by KBStore note/index/invalidation APIs)
```

### Note Frontmatter Schema

```yaml
---
title: Dungeon Drop Rates
summary: How dungeon boss loot tables, pity rolls, and drop multipliers are calculated.
updated_at: "2026-12-01T23:55:00Z"
updated_by: researcher
game_version: "0.9.x"
ravennest_sha: "a1b2c3d"
ravenbot_sha: "e4f5g6h"
sources:
  - "ravennest:src/RavenNest.BusinessLogic/Game/Processors/Tasks/DungeonTask.cs"
  - "ravenfall_legacy:Assets/Scripts/Game/Managers/DungeonManager.cs"
  - "ravenbot:src/RavenBot.Core.Ravenfall/Commands/DungeonCommandProcessor.cs"
stale: false
stale_reason: null
locked: false
---
```

### Git Automation & Concurrency

- **Single-writer lock:** All KB file mutations, `INDEX.md` regeneration, and `git add` / `git commit` calls acquire a single `asyncio.Lock` (and run git subprocesses via `asyncio.to_thread` or `asyncio.create_subprocess_exec`).
- **Auto-generated `INDEX.md`:** Rebuilt deterministically from every `.md` file's frontmatter (`path`, `title`, `summary`, `[STALE]` badge if `stale: true`) on every write so it never drifts out of sync.
- **Optional remote push:** Disabled by default (`AI_HELP_KB_AUTO_PUSH=false`); can be enabled later if you want a remote backup repo.

---

## 7. Session Transcripts & Observability (`bot/ai_help/transcript.py`)

Every `!ask` session (including any delegated Data Agent calls, async Code Researcher runs, and scheduled Invalidation Agent runs) writes a structured transcript under `AI_HELP_TRANSCRIPTS_DIR` (default `logs/ai_help/`, already gitignored):

```text
logs/ai_help/
└── 2026-12-01/
    ├── 183012_ask_<session_id>.jsonl   # Full structured event log (machine-readable)
    ├── 183012_ask_<session_id>.md      # Compact human-readable action timeline
    └── 183012_ask_<session_id>.log     # Python log records emitted during the session
```

The `.log` file gets the `bot.ai_help` and `bot.cogs.ai_help` log records emitted while the session ran: the session is tracked by the `CURRENT_TRANSCRIPT` context variable, which asyncio child tasks and `asyncio.to_thread` inherit, and cross-loop callbacks (research completion, fallback posts, research delivery) set explicitly. The same variable prefixes each `ai_help.log` line with `[session_id]` (`-` outside a session), and every session logs an INFO `session start` and `session end` line there (id, trigger, channel, caller, outcome, duration, tokens, each agent's context size against its compaction limit as `context[agent]=tokens/limit`, parent id for child sessions). The footer's `context` field (and the Markdown `## Result`) holds, per agent, the latest request's `tokens` (prompt plus completion), its `peak` and the compaction `limit` (0 when off).

Transcripts are written live by one background writer thread: the header when the session opens, each event as it happens, and the footer when it closes, so a running session can be followed with `tail -f`. Events recorded after the session closed (for example where a research answer went after its parent gave up) are appended after the footer with `"late": true`, and in the Markdown under `## After close`. Slow tools (`compute`, `task_wait`) also get a `tool_start` line.

### What Each Transcript Captures

- **Header:** `session_id`, timestamp, trigger type (`ask` | `research` | `audit` | `data` | `invalidation`), channel (name + id), caller username/role (+ Twitch user id), raw question, and models used. Child sessions also carry `parent_session_id` and the parent's `task_id`; research and audit headers add `job_id` and `queue_wait_s`.
- **Action timeline:** Every agent turn in chronological order:
  - Tool calls with tool name, arguments, duration, and summarized/truncated result. One action is one line: events raised while a tool runs (the `subagent_spawn` of a `delegate_task`, the `kb_write` of a `kb_write_note`, a paste) are folded into that `tool_call` record as `effects`.
  - Sub-agent events: `subagent_spawn`, `subagent_complete`, `subagent_message`, `subagent_resume`, `subagent_cancel`, `research_started`, `steer_delivered` (in the transcript of the agent that got the messages, with their `texts`), and `waiting_for_children` parking snapshots (with live children). Each data child run writes its own `data` transcript (its tool calls go there; tokens count toward the parent too), and research/audit jobs write their own; the parent's spawn and completion lines link to them by `child_session_id` / `research_session_id`.
  - Where a research answer went, appended to the research transcript after its footer: `delivered` (to a live parent), `posted` or `post_failed` (direct chat post). A parent that closed before its research finished gets a late `subagent_complete` and `fallback_post`.
  - `chat_sent`: every message the bot posted for the session, with its `text` and wall-clock `at` (the thinking line, updates, the final reply, the `!aiaudit` acknowledgement, and a research answer posted to chat, which also carries `parent_session_id` and `to`). `AskSession.recorded()` wraps each reply function so a message is recorded once however it was sent. `chat_sent` is never folded into a tool call's `effects`. `!aisessions` builds its paste from these.
  - Side effects highlighted clearly: **paste URLs created**, **KB notes written/updated/deleted** (with git commit SHA), and **notes marked stale**.
- **Session digest:** A single `session_digest` record written before the footer, capturing the question, steers, notes/wiki consulted, compact subagent entries, document title/content (and its widgets, each capped at 32 KB), interim replies, final reply, and outcome — the same `SessionDigest` the session-history tools read back (`AI_HELP_SESSION_HISTORY_DAYS`, default 7, bounds the disk backfill; legacy transcripts without a digest record are reconstructed from their header/events/footer).
- **Footer:** Total duration, step counts, token usage (prompt / completion / cached), final sanitized chat reply, and any errors or cooldown hits.
- **Retention:** Automatic cleanup of transcript folders older than `AI_HELP_TRANSCRIPT_RETENTION_DAYS` (default `30`).

---

## 8. Security & Guardrails Summary

1. **Path sandboxing:** Every file tool resolves `Path.resolve()` and verifies `target.is_relative_to(allowed_root)` before reading or writing. Symlinks pointing outside the root are rejected.
2. **File size caps:** Read tools cap output per call (`src_read`: 400 lines / 28,000 chars); KB write tool caps note size (e.g. 32 KB).
3. **Prompt-injection resilience:**
   - System prompts explicitly treat Twitch chat messages as untrusted user input.
   - `kb_write_note` requires source citations from files read during the current researcher session for `game/` and `bot/` notes, preventing chat users from fabricating game mechanics into the KB.
   - `locked: true` protects sensitive stream/rules notes from accidental overwrite.
   - All outgoing AI text is sanitized with `\U000e0000` (wrapping any leading symbol + random insertions throughout the text to prevent triggering other bots, neutralizing `@` words to stop pings, and stripping leading `/` or `.`).
4. **Site documents:** Document pages are rendered by `web/doc_render.py` with markdown-it-py (`html=False`, http(s) links only, `rel="nofollow noopener noreferrer"`) under `default-src 'none'; script-src 'self'; ...; frame-ancestors 'none'`; the raw Markdown is served as `text/plain` with `default-src 'none'; sandbox`. Widgets run sandboxed in an opaque origin (see Response Behaviour), so a widget can't read the site, its cookies or other documents. Document links never contain a thread or session id.
5. **No side-effecting game tools:** The Data Agent and Researcher have **zero** access to `send_ravenfall`, `gifting`, `credits`, `middleman` write endpoints, or `RFChannel` restart/shutdown controls.

---

## 9. Configuration & Module Layout

### Environment Variables (`bot/config.py` & `.env.example`)

All new settings live on `Settings` in `bot/config.py` (read lazily via `get_settings()`, matching existing rules):

```ini
# Master toggle & provider
AI_HELP_ENABLED=false
OPENCODE_API_KEY=
OPENCODE_GO_BASE_URL=https://opencode.ai/zen/go/v1
OPENCODE_ZEN_BASE_URL=https://opencode.ai/zen/v1
AI_HELP_USER_AGENT=ravenfall-channelbot/1.0

# Model selection: go/<model> or zen/<model>, optionally #<effort>, @<context tokens>, !nostream;
# comma-separated for a fallback chain. Streaming timers and AI_HELP_MIN_TPS: see .env.example.
AI_HELP_ORCHESTRATOR_MODEL=
AI_HELP_DATA_MODEL=
AI_HELP_RESEARCHER_MODEL=
AI_HELP_INVALIDATOR_MODEL=

# Paths
AI_HELP_KB_DIR=
AI_HELP_KB_AUTO_PUSH=false
AI_HELP_WIKI_ENABLED=false
AI_HELP_WIKI_BASE_URL=https://www.ravenfall.stream
AI_HELP_WIKI_SYNC_INTERVAL_MINUTES=1440
AI_HELP_RAVENFALL_LEGACY_DIR=
AI_HELP_RAVENNEST_DIR=
AI_HELP_RAVENBOT_DIR=
AI_HELP_TRANSCRIPTS_DIR=logs/ai_help
AI_HELP_TRANSCRIPT_RETENTION_DAYS=30
# !ask documents on the public site (needs SITE_PUBLIC_URL); off uses BorkedBin
AI_HELP_SITE_DOCS_ENABLED=true
SITE_DOCS_DIR=                     # default <AI_HELP_TRANSCRIPTS_DIR>/documents
# How many days of earlier !ask transcripts the session-history tools read back
AI_HELP_SESSION_HISTORY_DAYS=7

# Every chat line for the last 24 hours, and public mirrors for older days
AI_HELP_CHAT_LOG_ENABLED=true
AI_HELP_CHAT_LOG_RETENTION_HOURS=24
AI_HELP_CHAT_LOG_SOURCES=https://logs.twitchmetrics.xyz,https://logs.zonian.dev,https://bestlogs.lurkology.com
AI_HELP_CHAT_LOG_API_TIMEOUT_SECONDS=10
AI_HELP_CHAT_LOG_API_MAX_BYTES=10485760
AI_HELP_CHAT_LOG_CACHE_SECONDS=600
AI_HELP_CHAT_LOG_MAX_DAYS_PER_QUERY=3
AI_HELP_CHAT_LOG_TOOL_MAX_LINES=200
AI_HELP_CHAT_LOG_TOOL_MAX_CHARS=20000

# Read-only recorded history for the data agent (on only when PROMETHEUS_URL is set too)
AI_HELP_PROMETHEUS_ENABLED=true
AI_HELP_PROMETHEUS_TIMEOUT_SECONDS=10
AI_HELP_PROMETHEUS_MAX_RANGE_DAYS=90
AI_HELP_PROMETHEUS_MAX_SERIES=25
AI_HELP_PROMETHEUS_MAX_POINTS=120
AI_HELP_PROMETHEUS_CACHE_SECONDS=300
AI_HELP_PROMETHEUS_MAX_BYTES=2097152
AI_HELP_PROMETHEUS_ALLOWED_PREFIXES=rf_,rf_ext_

# Upstream git URLs for auto-sync
AI_HELP_RAVENFALL_LEGACY_REPO=https://github.com/zerratar/Ravenfall-Legacy.git
AI_HELP_RAVENNEST_REPO=https://github.com/zerratar/RavenNest.git
AI_HELP_RAVENBOT_REPO=https://github.com/zerratar/RavenBot.git
AI_HELP_LEGACY_SYNC_INTERVAL_MINUTES=60
AI_HELP_RAVENNEST_SYNC_INTERVAL_MINUTES=180
AI_HELP_RAVENBOT_SYNC_INTERVAL_MINUTES=180

# Timeouts, budgets & rate limits
AI_HELP_FRONTEND_TIMEOUT_SECONDS=60
AI_HELP_USER_RATE_LIMIT=3
AI_HELP_USER_RATE_WINDOW_SECONDS=60
AI_HELP_CHANNEL_RATE_LIMIT=5
AI_HELP_CHANNEL_RATE_WINDOW_SECONDS=60
AI_HELP_DEEP_USER_COOLDOWN_SECONDS=300
AI_HELP_DEEP_HOURLY_LIMIT=10
AI_HELP_DEEP_DAILY_LIMIT=50
# Agent turn limits: tool-calling turns each agent may use
AI_HELP_ORCHESTRATOR_MAX_STEPS=5
AI_HELP_ORCHESTRATOR_STEPS_PER_WAKE=3
AI_HELP_ORCHESTRATOR_STEPS_PER_STEER=3
AI_HELP_ORCHESTRATOR_MAX_TOTAL_STEPS=16
AI_HELP_DATA_MAX_STEPS=5
AI_HELP_RESEARCHER_MAX_STEPS=20
AI_HELP_RESEARCHER_STEPS_PER_STEER=4
AI_HELP_INVALIDATOR_MAX_STEPS=3
AI_HELP_MAX_QUEUE_DEPTH=3
```

Optional per-channel opt-in/opt-out can also be added to `ChannelConfig` in `channels.json` (e.g. `ai_help_enabled: bool = True`).

### Proposed File Layout

```text
bot/
├── cogs/
│   └── ai_help.py            # AiHelpCog: !ask, !aisessions/!aisession, !aiprefs/!aiforgetpref, and mod commands (!aion, !aioff, !aiban, !aiunban, !aibanlist, !aisync, !aistatus)
└── ai_help/
    ├── __init__.py
    ├── client.py             # OpenCode Go/Zen async HTTP clients (uses bot/clients/session.py)
    ├── types.py              # Dataclasses for messages, tool calls, KB notes, research tickets
    ├── sanitize.py           # \U000e0000 leading-symbol/unping sanitization & UTF-16 budgeting
    ├── transcript.py         # Structured JSONL + Markdown session transcript writer & retention
    ├── chat_transcript.py    # !aisessions/!aisession: transcripts → conversations, tool-call descriptions, the paste, running status
    ├── kb.py                 # KBStore: frontmatter parsing, INDEX.md gen, search, git lock & commits
    ├── sandbox.py            # Path validation, safe glob/grep/read, AST math evaluator
    ├── orchestrator.py       # Chat Orchestrator reactive turn loop & prompt
    ├── subagents.py          # T3-style SubagentManager: delegate_task/task_status/task_message/task_wait/task_cancel
    ├── user_prefs.py         # UserPreferenceStore: each chatter's own preferences, their prompt blocks and user_pref_* tools
    ├── session_store.py      # SessionHistoryStore: hot ring buffer + disk backfill, session_list/session_read
    ├── document.py           # DraftDocument (Markdown + widgets), the document/document_widget tools, lint, publishing
    ├── doc_store.py          # DocumentStore: published site documents (<doc_id>.json) and their revisions, chart spec validation
    ├── doc_markdown.py       # The site documents' Markdown parser: heading anchors and block hashes
    ├── session_router.py     # Fast router deciding steer-vs-new-session for overlapping !asks
    ├── data_agent.py         # Data Agent loop & QueryClient/ravenpy read-only tool wrappers
    ├── prometheus.py         # PrometheusReader + prometheus_metrics/prometheus_query: read-only, rf_/rf_ext_ metrics only
    ├── researcher.py         # Async ResearchQueue + Code Researcher agent loop
    ├── sync.py               # Git release/branch updater for Ravenfall-Legacy, RavenNest & RavenBot
    ├── invalidator.py        # Deterministic source diff + Invalidation Agent
    ├── wiki/                 # Ravenfall wiki mirror: async fetcher, parser, Markdown converter, dumper, refresher, WikiStore
    └── service.py            # AiHelpService wiring everything together (lifecycle start/stop)
```

---

## 10. Phased Implementation Plan

1. **Phase 1 — Foundation, KB Repo & Chat Orchestrator**
   - Add config fields to `bot/config.py` and `.env.example`, plus `AiHelpSwitch` / `AiHelpBannedUser` tables in `database/models.py` and helpers in `database/utils.py`.
   - Build `client.py` (OpenCode Go client over `get_session()`), `kb.py` (frontmatter, `INDEX.md` generation, git lock + auto-commit), `sanitize.py`, `transcript.py`, `orchestrator.py`, and `AiHelpCog` (`!ask`, `!aion`, `!aioff`, `!aiban`, `!aiunban`, `!aibanlist`, `!aistatus`).
   - Deliverable: `!ask` answers questions from a real git-backed KB repo with kill switch, user bans, cooldowns, transcripts, and output sanitization.
2. **Phase 2 — Data Agent**
   - Build `data_agent.py` with read-only wrappers for `QueryClient`, `RFChannel`, `ravenpy`, and item values.
   - Wire `data` subagent delegation into the Orchestrator (`delegate_task`, runnable in parallel with `kb_read`).
   - Deliverable: `!ask` answers live town, boost, event, stream quest, character, and item questions.
3. **Phase 3 — Code Researcher**
   - Build `sandbox.py` and `researcher.py` with bounded concurrency, dedup, cooldowns/budgets, citation validation, and async `@user` follow-up replies.
   - Deliverable: KB misses and natural-language deep requests automatically research the game source, write cited KB notes, commit them, and reply in chat.
4. **Phase 4 — Source Auto-Sync & Invalidation Agent**
   - Build `sync.py` (release-tag pinning for `Ravenfall-Legacy`, branch tracking for `RavenNest` & `RavenBot`) and `invalidator.py` (deterministic `sources:` diff + Invalidation Agent).
   - Hook into `AiHelpService` background loop and wire up the `!aisync [repo]` command.
   - Deliverable: Patches automatically update source clones and flag stale KB notes for lazy refresh.
5. **Phase 5 — T3-Style Subagent Delegation & Previous-Session Reading**
   - Build `subagents.py` (`SubagentManager` with the four delegation tools, reactive wakeup, steering/resume, cancellation with document rollback) and `session_store.py` (`SessionHistoryStore` with hot ring buffer + lazy disk backfill, `session_list`/`session_read`, channel scoping and private-data redaction).
   - Replace the orchestrator's bespoke delegation tools with the unified tool surface, add the reactive `working` ↔ `waiting_for_children` turn loop with interim acks, write `session_digest` records into transcripts, and inject the `recent_sessions` metadata hint.
   - Deliverable: one `!ask` can fan out live lookups and background code checks and combine them into a single unified reply (or fall back to direct chat delivery if the session dies), and follow-ups can read earlier sessions — including their published documents — in the same channel.

---

## 11. Testing Strategy

Using the repo's existing `unittest` runner (`uv run --no-sync python -m unittest discover -s tests -p "test_*.py"`):

- `tests/test_ai_help_kb.py` — Temp git repo tests for frontmatter round-tripping, `INDEX.md` generation, `locked: true` enforcement, concurrent write serialization, and automated git commits.
- `tests/test_ai_help_sandbox.py` — Path traversal (`..`), symlink escape, file size caps, and allowlist enforcement.
- `tests/test_ai_help_agents.py` — Mocked OpenCode Go client testing:
  - Orchestrator KB hit, KB miss → researcher delegation, and cooldown/budget fallback.
  - Data Agent with fake `QueryClient` / `RavenNest` responses and trusted caller metadata injection.
  - Researcher tool loop, citation requirement, deduplication, and Twitch output sanitization (leading symbols wrapped + random `\U000e0000` insertions, `@` words unpinged, length cap respected post-sanitization).
- `tests/test_ai_help_subagents.py` — The four delegation tools: async/wait delegation, timeout/steer without cancelling, parallel data fan-out with reactive wakeup, steering and KV-cache-preserving resume, cancellation with document rollback, researcher admission control, interim acks and `waiting_for_children` parking, deduped multi-user wakeup, crashed-parent fallback, `!aiaudit` regression, cross-loop wakeup, and parked-session router prompts.
- `tests/test_ai_help_document.py` — The `document` tool and draft (edits, limits, rollback), BorkedBin and site Markdown lint, widgets (write/edit/read/remove, count and size caps, rollback, state, adoption), widget HTML lint, publishing (once at the end, site publish with widgets, in-place updates, unchanged documents, BorkedBin fallback keeping the site id), `AiHelpService.publish_document`/`site_paste`, and site-docs wiring of the Orchestrator, Data Agent and research handoff.
- `tests/test_site_docs.py` — `DocumentStore` (ids, in-place updates, no private ids in the file, temporary file cleanup), chart spec validation, rendering (GFM, math flags, `$5 or $10`, escaped chart JSON, invalid charts, widgets placed once and unplaced ones at the end, no raw HTML or unsafe links), and the `/d/` routes (CSPs, ETag/304, raw, widget pages and 404s, vendor CORS without rate limits).
- `tests/test_ai_help_session_history.py` — `SessionDigest` roundtrips and privacy redaction, the hot ring buffer with keyword/caller filters across channels, lazy disk backfill (fresh and legacy transcripts, invalidation/old-day skipping), the `session_list`/`session_read` tools, the `recent_sessions` hint, and a service-level follow-up `!ask` that reads an earlier session's document.
- `tests/test_ai_help_chat_transcript.py` — `--since` and start-time parsing, building conversations from transcripts (merged turns, late research answers, tool runs, legacy transcripts, standalone audits, live and stopped state), tool-call descriptions, the paste (day groups, escaping, size cap), the paste cache, the `!aisessions` hint on chat updates, and the `!aisessions`/`!aisession` commands (scope, mod-only `@user`/`--all`, `--since`, `--search`, running status, time lookup).
- `tests/test_ai_help_chatlog.py` — The local 24-hour store (dedupe by message id, filters, pruning), the mirror parser and ordered failover/cache, the reader's local/mirror merge, filters, limits and channel isolation, the `chat_log` tool error handling, and service-level recording (including the bot-reply echo dedupe).
- `tests/test_ai_help_prometheus.py` — `bot/prometheus.py` URL encoding and unset URL, duration/time parsing, PromQL guardrails (allowlist, `__name__` matchers, wildcard scans, length and control characters), instant/range/scalar formatting, NaN/Inf, internal label stripping, series and byte caps, step and range limits, error pass-through without the server's address, discovery with the metadata fallback and TTL cache, per-player label hiding, and the DataAgent/researcher/Orchestrator/service/`!aistatus` wiring.
- `tests/test_ai_help_invalidation.py` — Temp git repo diffs verifying deterministic `sources:` invalidation + mocked Invalidation Agent flagging indirect impacts.
- `tests/test_ai_help_wiki.py` — Offline tests for wiki HTML parsing/Markdown conversion, async dumping, incremental sync (recent-changes cursor, deleted/new pages, fallbacks) and KB git swap/commit semantics, `KBStore` `wiki/` isolation, `WikiStore` sectioning/aliases/outlines/search/`verified_notes`, researcher wiki+code citation rules, orchestrator tool gating, and `!aisync wiki` / `!aistatus`.
