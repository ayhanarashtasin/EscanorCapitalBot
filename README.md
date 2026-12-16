# Telegram Company Assistant Bot

A lightweight, secure, self-hosted Telegram bot designed so an entire small company can manage tasks, assignments, persistent reminders, and a searchable project link directory directly inside a single existing Telegram group—with **no separate employee app, no website, no LLM/AI API, and no external SaaS**.

---

## Architecture

```text
Existing Telegram group (single allowlisted chat)
        │
        │ Telegram Bot API (outbound HTTPS long polling)
        ▼
Async Python application (python-telegram-bot 22.8, Python 3.11+)
  ├── Hard group allowlist & human-actor authorization boundary
  ├── Command & inline-callback handlers (24 registered commands)
  ├── Task, Member, Link, Search & Privacy services
  └── Durable async reminder worker (+ optional daily digest)
        │
        ▼
SQLite database (WAL mode, foreign keys, versioned migrations, online backup API)
```

- **Official Bot API only:** No userbots, session strings, phone login, or history scraping.
- **Privacy mode stays ON:** Add the bot as a normal group member—no Telegram group-admin privileges required. Ordinary group chat messages are never stored or logged.
- **Zero external URL fetches:** `/link` validates URLs syntactically and stores bookmarks; it never crawls or fetches stored URLs, and link previews are disabled in bot messages.

---

## Quick Start (Windows PowerShell & Linux/macOS)

### 1. Create or prepare your bot in `@BotFather`

1. Open [https://t.me/BotFather](https://t.me/BotFather) and run `/newbot` (or use your existing bot token).
2. Keep **Group Privacy enabled** (the default in BotFather).
3. Do **not** manually enter the command menu in BotFather—the application registers its commands automatically for your approved group on startup.
4. Create a small **test group** first (do not test directly in your production company group until live smoke tests pass) and add the bot as an ordinary member with permission to send messages.

### 2. Install dependencies

**Windows PowerShell** (works without changing your PowerShell execution policy):

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -r requirements-dev.txt
```

*(If your PowerShell execution policy permits script activation, you may alternatively run `.\.venv\Scripts\Activate.ps1` first.)*

**Linux / macOS:**

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-dev.txt
```

### 3. Configure `.env`

Create a local `.env` file (ignored by Git and Docker builds):

**Windows PowerShell:**
```powershell
Copy-Item .env.example .env
notepad .env
```

**Linux / macOS:**
```bash
cp .env.example .env
${EDITOR:-nano} .env
```

Set `BOT_TOKEN` (from `@BotFather`) and `ADMIN_USER_IDS` (comma-separated numeric Telegram user IDs of the boss/maintainers).

### 4. Discover your group's `ALLOWED_CHAT_ID` safely

If you do not yet know the group's negative numeric Chat ID (or an admin's numeric User ID), run the temporary discovery mode. It writes nothing to SQLite, registers no commands, sends no messages into Telegram, and listens **only** for `/chatid@<YourBotUsername>` in a group:

**Windows PowerShell:**
```powershell
.\.venv\Scripts\python.exe -m company_assistant discover
```

**Linux / macOS:**
```bash
python -m company_assistant discover
```

In your Telegram group, send:
```text
/chatid@YourBotUsername
```

Confirm the printed `Chat ID` (negative number, e.g. `-1001234567890`) and `User ID`, stop discovery with `Ctrl+C`, and paste them into `.env` as `ALLOWED_CHAT_ID` and `ADMIN_USER_IDS`.

> **Important:** Never run `discover` and normal polling (`run`) at the same time with the same bot token.

### 5. Run, stop, restart, and test

**Windows PowerShell:**
```powershell
# Start the bot
.\.venv\Scripts\python.exe -m company_assistant

# Stop cleanly: press Ctrl+C
# Restart: run the same command again

# Run offline linter, formatter check, and full automated test suite
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
.\.venv\Scripts\python.exe -m pytest -q
```

**Linux / macOS:**
```bash
python -m company_assistant
# Stop with Ctrl+C

python -m ruff check .
python -m ruff format --check .
python -m pytest -q
```

---

## Configuration Reference (`.env`)

| Variable | Required | Default | Description |
|---|---|---|---|
| `BOT_TOKEN` | Yes (`run`, `discover`) | — | BotFather API token. Never commit `.env` or paste the token into group chats. |
| `ALLOWED_CHAT_ID` | Yes (`run`) | — | Exact negative numeric ID of the single approved group/supergroup. Fails closed if missing/positive/invalid. |
| `ADMIN_USER_IDS` | Yes (`run`) | — | Comma-separated positive numeric Telegram user IDs of designated workspace admins. |
| `BOT_TIMEZONE` | No | `Asia/Dhaka` | Valid IANA timezone (validated at startup). Timestamps are stored in UTC and displayed in local time with timezone label. |
| `DATABASE_PATH` | No | `./data/assistant.sqlite3` | Persistent SQLite database path. In Railway/Docker, defaults to `/data/assistant.sqlite3` (auto-detected from `RAILWAY_VOLUME_MOUNT_PATH`). |
| `BACKUP_DIR` | No | *(empty locally; `/data/backups` in Docker/Railway)* | Directory for automatic rolling online SQLite backups. |
| `BACKUP_INTERVAL_HOURS` | No | `24` | Hours between automatic online SQLite backups (`0` disables scheduled backups; `0`–`168`). |
| `BACKUP_RETENTION_COUNT` | No | `7` | Number of rolling backup snapshots retained in `BACKUP_DIR` (`1`–`90`). |
| `PAGE_SIZE` | No | `8` | Entries per page (`1`–`25`). |
| `REMINDER_POLL_SECONDS` | No | `30` | Interval in seconds between SQLite reminder worker polls (`1`–`3600`). |
| `ENABLE_DAILY_DIGEST` | No | `false` | Optional daily group summary (`true`/`false`). Off by default. |
| `DAILY_DIGEST_TIME` | No | `09:00` | 24-hour local `HH:MM` time when daily digest sends (if enabled). |
| `LOG_LEVEL` | No | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`. Tokens are redacted automatically. |
| `SOFT_DELETE_PURGE_DAYS` | No | `30` | Days before soft-deleted tasks/links are permanently purged. |
| `PROCESSED_UPDATES_RETENTION_DAYS` | No | `7` | Days to retain update-replay deduplication keys. |

---

## Commands Reference

All 28 commands below are registered automatically in `Application.post_init` using `BotCommandScopeChat(chat_id=ALLOWED_CHAT_ID)` from a single command registry (`company_assistant/commands.py`). If multiple bots are present in your group or privacy mode blocks bare commands, address the bot explicitly (e.g. `/todo@YourBotUsername ...`).

### Primary & Mandatory Workspace Commands

| Command | Example | Behavior |
|---|---|---|
| `/todo` / `/task` | `/todo Complete Grabbit landing page` or reply with `/todo@Bot` | Add a persistent open task (supports multiline title + details, or replied-to text/caption) with inline buttons. |
| `/tasks` | `/tasks` or `/tasks 2` | Paginated **active** tasks (completed tasks move to `/archive`). |
| `/archive` | `/archive` or `/archive 2` | Paginated list of all previously completed tasks. |
| `/done` | `/done 1` | Mark task completed idempotently, remove it from `/tasks` into `/archive`, and cancel its pending reminders. |
| `/assign` | `/assign 1 @alex`, `/assign 1 123456789`, or reply with `/assign 1` | Assign task to a known human group member by numeric ID (resolves unambiguous `@username`, numeric ID, text mention, or reply). |
| `/mytasks` | `/mytasks` or `/mytasks 2` | Tasks assigned to the caller's numeric Telegram ID (survives username changes). |
| `/pending` | `/pending` or `/pending 2` | Paginated open and in-progress tasks, highlighting overdue items. |
| `/deadline` | `/deadline 1 2026-12-20` or `/deadline 1 2026-12-20 18:00` | Set deadline in `BOT_TIMEZONE` (date alone defaults to `23:59`; rejects invalid/ambiguous DST times; flags past dates as overdue). |
| `/addlink` / `/link` | `/addlink Grabbit Website https://example.com` or reply with `/addlink Grabbit` | Validate and append one HTTP(S) URL to the bottom of `/links` (e.g., after link 8 comes link 9). Duplicate active URLs return the existing number. |
| `/links` | `/links` or `/links 2` | Paginated project link directory in ascending numbered sequence (`1.`, `2.`, `3.`, ...) with clickable buttons. |
| `/removelink` | `/removelink 1` | Remove the link at that list number (creator or admin) and shift all remaining links up (`2` becomes `1`, etc.). |
| `/search` | `/search Grabbit` or `/search Grabbit --page 2` | Unicode-friendly case-insensitive literal substring search across tasks and links, paginated with `Task #` / `Link #` labels. |
| `/remind` | `/remind 1 2026-12-20 17:00`, `/remind 1 18:00`, `/remind 1 in 30m` | Schedule a persistent SQLite reminder (`m`, `h`, `d` relative units or next local `HH:MM`). |
| `/help` | `/help` | Show implemented commands, syntax, reply tips, and permissions. |

### Auxiliary Commands (12)

| Command | Behavior |
|---|---|
| `/start` | Welcome and quick-start examples in the approved group (generic notice with zero workspace data in private chats). |
| `/whoami` | Display your numeric Telegram User ID and register your identity for assignments. |
| `/members [page]` | Paginated list of known observed members (note: not a full Telegram group roster). |
| `/inprogress <id>` | Change an `OPEN` task to `IN_PROGRESS`. |
| `/reopen <id>` | Reopen a `DONE` task to `OPEN` (preserves deadline; does not recreate canceled reminders). |
| `/edit <id> <text>` | Update task title/description (creator or admin). |
| `/priority <id> <low\|normal\|high>` | Set task priority (creator or admin). |
| `/delete <id>` | Request actor-bound expiring confirmation to soft-delete a task and cancel its pending reminders. |
| `/unlink <id>` | Request actor-bound expiring confirmation to soft-delete a saved link. |
| `/reminders [page]` | List upcoming reminders you created (admins see all upcoming group reminders). |
| `/cancelreminder <id>` | Cancel an unsent reminder (creator or admin). |
| `/privacy` | Display stored data, retention, and export/erasure summary. |

*(Note: `/chatid` is strictly for temporary `discover` mode and is intentionally not registered as a normal workspace command.)*

---

## Authorization & Operational Semantics

| Action | Authorized Actor |
|---|---|
| Create task/link, list, search, view details, view known members | Any human member in the allowlisted group |
| Assign/reassign, edit text, set deadline/priority, delete task | Task creator or configured bot admin |
| Start, complete, reopen, or create reminder on a task | Task creator, current assignee, or configured bot admin |
| Cancel reminder | Reminder creator or configured bot admin |
| Delete link | Link creator or configured bot admin |
| Confirm destructive deletion | Exact same initiating user, re-checked for authorization at confirmation time (5-min expiry, single-use) |

- **Known member resolution:** Because Telegram's Bot API does not offer a general group-member directory or reliable `getChatMember` lookup for non-admin bots, team members are registered when they run `/whoami`, use a command/button, or are replied to. When `getChatMember` is permitted, `left`/`kicked` users are rejected; otherwise the bot falls back to explicitly observed group members.
- **Reminder delivery semantics & caps:** Reminders are persisted in SQLite and claimed atomically with recoverable leases, `RetryAfter` handling, and bounded exponential backoff (max 8 attempts). Because Telegram `sendMessage` has no idempotency key, delivery is **at-least-once** (each notification includes a stable `Reminder #ID`). Limits: max 10 pending reminders per task, 50 per user, and 5 creations per minute per user.
- **Optional daily digest:** Disabled by default (`ENABLE_DAILY_DIGEST=false`). Set `ENABLE_DAILY_DIGEST=true` and `DAILY_DIGEST_TIME=09:00` in `.env` to post one concise morning summary per local date (deduplicated across restarts in `digest_state`).

---

## Admin CLI (Backup, Restore, Group Migration & Privacy)

All administrative tools run locally against `DATABASE_PATH` (configured via `.env` or `--env-file`):

```powershell
# Online SQLite backup (safe while the bot is running)
.\.venv\Scripts\python.exe -m company_assistant backup --out .\backups\assistant-2026-12-15.sqlite3

# Restore a verified backup (STOP the bot first; automatically preserves a pre-restore backup)
.\.venv\Scripts\python.exe -m company_assistant restore --from .\backups\assistant-2026-12-15.sqlite3 --confirm-restore

# Migrate records after a Telegram group upgrades to a supergroup (STOP the bot first)
.\.venv\Scripts\python.exe -m company_assistant migrate-group --old-chat-id -123456 --new-chat-id -100123456 --confirm-migrate

# Admin-only personal data export (never exposed in group chat)
.\.venv\Scripts\python.exe -m company_assistant privacy export --chat-id -1001234567890 --user-id 1495582632 --out .\exports\user.json

# Admin-only confirmed personal data erasure / redaction
.\.venv\Scripts\python.exe -m company_assistant privacy erase --chat-id -1001234567890 --user-id 1495582632 --confirm-erase

# Purge soft-deleted records past retention window
.\.venv\Scripts\python.exe -m company_assistant privacy purge
```

---

## Troubleshooting

- **Conflicting webhook on startup:** The bot intentionally refuses to delete an existing webhook or pending updates automatically. Inspect your bot in `@BotFather` or via the Bot API (`getWebhookInfo` / `deleteWebhook`) only after confirming nothing else relies on that webhook.
- **`Conflict` error:** Another process (or a `discover` session) is already polling with the same `BOT_TOKEN`. Ensure only **one** process runs per bot token.
- **Group upgraded to supergroup:** Telegram changes the numeric `chat_id` (usually adding `-100`). The bot logs a clear warning and refuses to silently trust the new ID. Stop the bot, run `backup`, run `migrate-group --confirm-migrate`, update `ALLOWED_CHAT_ID` in `.env`, and restart.
- **Exposed bot token:** Immediately open `@BotFather` → `/mybots` → select your bot → **API Token** → **Revoke current token**, update `.env` (or your host secret store), and restart the bot.

---

## Live Smoke-Test Checklist (Approved Test Group Only)

Run these steps in an owner-approved **test group** with **two human users** (e.g., Boss + Team Member) before adding a production bot to the real company group. Use the actual task/link IDs returned by the bot and future dates relative to test time:

1. Start the bot; verify startup logs show bot identity and command registration, then type `/` in the test group and confirm the menu appears.
2. Boss sends `/task@YourBotUsername Complete Grabbit landing page` → confirm one task card with ID and inline buttons (`Start`, `Complete`, `Assign`, `Set deadline`, `Details`).
3. Second member sends `/whoami@YourBotUsername`; Boss assigns the task via `/assign <id> <@user|id>` or by replying `/assign <id>` → confirm assignment and verify the member sees it via `/mytasks`.
4. Boss sets a future deadline with `/deadline <id> YYYY-MM-DD HH:MM` and schedules `/remind <id> in 2m` → confirm exact local time with timezone label and wait ~2 minutes for one reminder to arrive.
5. Assignee taps **Start**, then **Complete** (or sends `/done <id>`) → confirm status is `Done`, pending reminders are canceled, and `/pending` excludes the task.
6. Reply to an ordinary text message with `/task@YourBotUsername` → confirm task created from reply text while the original message remains untouched.
7. Send `/link Grabbit Website https://example.com`, send the same command again, then run `/links` and `/search Grabbit` → confirm single link record (duplicate returns existing ID), clickable URL button, and labeled `Task #` / `Link #` search results.
8. Have an unrelated member attempt an unauthorized mutation (`/edit` or `/delete`) and issue `/tasks` from a private DM or different group → confirm denial/ignore with zero workspace data leaked.
9. Stop the bot (`Ctrl+C`), restart it, and verify saved tasks, links, and future/missed reminder recovery survive restart.
10. Run `/delete <id>`, have a **different** user tap **Confirm delete** (must be rejected), then have the initiator tap **Confirm delete** (item hidden from lists and search).

---

## Optional Future Work (Not Implemented in MVP)

These are intentionally out of scope unless explicitly requested later:
- Multi-group / multi-tenant workspaces
- Automatic deadline-based reminders (distinct from explicit `/remind` entries)
- Recurring tasks or recurring reminders
- External SaaS integrations, web dashboard, or Telegram Mini App

See [DEPLOYMENT.md](DEPLOYMENT.md) for step-by-step **Railway**, Docker Compose, and Linux `systemd` hosting, [PRIVACY.md](PRIVACY.md) for the customizable company privacy policy, and [TEST_REPORT.md](TEST_REPORT.md) for verified test results.
