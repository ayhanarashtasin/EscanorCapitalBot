# Telegram Company Assistant Bot — End-to-End Implementation Specification

## 0. Instruction to the coding agent

You are the senior backend engineer responsible for delivering a complete, working, secure Telegram company assistant bot. Treat this document as the product requirements, engineering plan, and acceptance criteria. Implement the project, not merely a proposal or tutorial. Work in the current repository; inspect any existing files first, preserve unrelated work, and reuse compatible components. If the repository is empty, initialize the project. Do not stop after scaffolding or registering commands. Implement every mandatory feature, run tests, fix failures, and document exact setup and deployment steps.

The user will create the bot in Telegram's official @BotFather and supply the bot token securely. The user wants the existing company Telegram group to be the only interface used by employees. The primary use cases are saving project links and turning messages into trackable tasks. No website, separate employee app, LLM, paid AI API, or external productivity SaaS is required. Make the bot easy for a nontechnical boss to use.

Work independently on reversible local development decisions. Do not request credentials before the offline implementation and tests are ready. Do not deploy, purchase hosting, change the live group's permissions, delete production data, or send test messages to the real company group without the owner's authorization. Never claim that deployment or live testing succeeded unless actually verified. If a required environment or permission is unavailable, complete everything else and report the precise blocker and the smallest next step.

## 1. Product vision and scope

**Working name:** Company Assistant (configurable; the user can choose the final BotFather name/username).

**User experience:** The boss sends `/task Complete the Grabbit landing page` in the company group. The bot saves it immediately, returns a task ID and inline action buttons, and any authorized user can retrieve the current task board. The boss can also save a project URL with `/link`, and the team can retrieve it from `/links` or `/search` instead of scrolling through chat history.

**Mandatory:** All 12 originally requested commands; programmatic command registration; task creation and management; assignments; persistent reminders; link directory; search; inline buttons; group-only authorization; SQLite persistence; tests; setup and deployment documentation. Add only the small auxiliary commands needed for usability and privacy, specified below.

**Out of scope:** AI chat, autonomous monitoring of ordinary messages, scraping links, importing historical group messages, web dashboard, Telegram Mini App, voice processing, attachments storage, billing, multi-tenant SaaS, and broad employee surveillance. Do not build these unless explicitly requested later.

The bot must be added to a group or supergroup. A conventional group-member bot cannot simply be inserted as a third participant into an existing one-to-one private chat; create a group with the participants if needed. The Bot API does not provide a general retrospective group-history API. Do not promise to recover old messages automatically: users may reply to or forward old messages that Telegram actually delivers to the bot.

## 2. Recommended implementation stack

Use Python 3.12 (or a supported, compatible Python 3.11+ version), the maintained async `python-telegram-bot` library, SQLite with `aiosqlite`, `python-dotenv` for local configuration, `pytest` and `pytest-asyncio` for tests, and `ruff` for formatting/linting. Use `zoneinfo` plus `tzdata` where required, including Windows. Select currently compatible stable dependencies, verify their APIs in official docs, and pin the exact tested versions in a requirements or lock file. Do not invent a version or use the unrelated `telegram` package.

Use Telegram long polling with one running bot process. It requires outbound HTTPS, no public HTTP endpoint or custom domain. Use a periodic async reminder worker with durable SQLite state; `python-telegram-bot` JobQueue is optional if its extra dependency is installed. Do not rely on an in-memory job scheduler alone. Initialize and stop background work through the library's lifecycle hooks. Keep code portable across Windows, Linux, and Docker.

Architecture:

```text
Existing Telegram group
        |
        | Telegram Bot API (long polling / responses)
        v
Async Python application
  |-- command and callback handlers
  |-- authorization / validation
  |-- task, member, link and search services
  |-- durable reminder worker
        |
        v
SQLite database on persistent storage
```

A static GitHub Pages site cannot run this continuously. GitHub stores source code; a continuously running process on a local computer, VPS, or persistent worker host runs the bot. Do not promise a particular hosting service is free or always-on without verifying its actual current limits. Default deployment is one container or service instance with a persistent volume. If the owner wants a serverless alternative later, that is a separate architecture decision.

## 3. Configuration and safe initial setup

Create `.env.example` with documented defaults and placeholders only:

```dotenv
BOT_TOKEN=
ALLOWED_CHAT_ID=
ADMIN_USER_IDS=
BOT_TIMEZONE=Asia/Dhaka
DATABASE_PATH=./data/assistant.sqlite3
PAGE_SIZE=8
REMINDER_POLL_SECONDS=30
ENABLE_DAILY_DIGEST=false
DAILY_DIGEST_TIME=09:00
LOG_LEVEL=INFO
```

- `BOT_TOKEN`: bot authentication token from @BotFather, not Telegram account password or MTProto api_id/api_hash. Required for real Telegram access, not offline tests. Use a local ignored `.env` or deployment secret manager. Do not ask the owner to paste secrets into source files, this specification, a public repo, or a group chat. If the token was exposed, instruct the owner to revoke/rotate it in BotFather. Do not echo it in logs or errors; sanitize URLs and HTTP client exception output that may embed it.
- `ALLOWED_CHAT_ID`: exact numeric ID of the approved company group/supergroup (usually negative). Require it in normal operation and fail closed on invalid/missing value. Support one group initially; no automatic group enrollment. Document safe reconfiguration if a group migrates to a supergroup; do not silently trust a new ID or lose existing records. If implementing migration, accept only a genuine Telegram migration update for the approved chat and require explicit admin/config reconciliation, plus a backup.
- `ADMIN_USER_IDS`: comma-separated numeric Telegram IDs of the designated workspace admins (typically boss and optional maintainer). They control sensitive operations; Telegram group admins are not automatically bot admins. Require at least one configured admin in normal operation. Never authenticate by username alone.
- `BOT_TIMEZONE`: configurable IANA timezone, default Asia/Dhaka as a starting assumption. Store timestamps in UTC and present local times with timezone labels. Validate at startup.
- `DATABASE_PATH`: persistent writable location outside ephemeral container storage. Create directories safely and back up existing data before destructive schema changes.
- Optional settings are not questions the owner must answer before implementation.

### Minimal owner onboarding (provide exact instructions in README)

1. Open https://t.me/BotFather, issue `/newbot`, select a name and unique username, and copy the token into the local `.env` or host secret configuration. Do not manually enter the command list; the code registers it.
2. Create a small temporary test group, add the bot as an ordinary member, keep privacy mode enabled, and ensure the bot can send messages. Do not grant admin privileges merely to handle tasks. Test group first; company group only after authorization.
3. If IDs are not known, implement an explicit, separate, temporary discovery command-line mode such as `python -m company_assistant discover`. It uses the bot token, performs no database writes, registers no global commands, sends no unsolicited messages, accepts only `/chatid@<bot_username>` addressed to the bot in a group, and prints only chat ID and issuing user's ID to the local terminal. Do not log arbitrary messages or usernames. The owner and designated admins each issue the command, confirm the printed IDs belong to the expected group/users, then stop discovery. Do not allow discovery and normal polling to run concurrently. If an existing webhook prevents polling, explain how to resolve it; do not delete the webhook or pending updates without owner approval.
4. Set the verified `ALLOWED_CHAT_ID` and `ADMIN_USER_IDS`. Start the bot normally. It should validate config, initialize schema, verify bot identity, register the command menu for the allowed chat, and begin polling. If the bot has previously been used elsewhere, report possible command-scope or webhook conflicts; never clear unrelated scopes automatically.
5. Run the live smoke tests with two real users in the test group. After the owner approves production deployment, repeat ID configuration for the company group (prefer a separate test bot/database), deploy to a persistent host, and add the production bot to the company group. The owner needs to authorize any real group communication, hosting, and infrastructure changes.

## 4. Command contract

Register the following commands automatically in `Application.post_init` via `set_my_commands`, using `BotCommandScopeChat(chat_id=ALLOWED_CHAT_ID)` for the main menu. Keep English descriptions short and stable. Register all relevant `CommandHandler`s from the same registry so the menu, help and actual code cannot drift. Use targeted commands such as `/task@CompanyAssistantBot` in groups if privacy mode or other bots interfere; do not require privacy mode to be disabled. Telegram chooses when it delivers a bare command in privacy mode, so do not guarantee bare `/task` always reaches the bot when several bots are present.

| Command | Exact examples | Expected behavior |
|---|---|---|
| `/task` | `/task Complete the landing page`; reply to a message with `/task@BotUsername` | Create a persistent open task, optionally use replied-to text/caption, confirm with ID and buttons. No argument and no reply: show usage, or a targeted reply prompt (if implemented). |
| `/tasks` | `/tasks`; `/tasks 2` | Show tasks (open first, then completed), with IDs, assignees, deadlines, statuses, and paginated navigation. |
| `/assign` | `/assign 1 @alex`; reply to a member's message with `/assign 1`; `/assign 1 123456789` | Assign existing task to a known group member using their numeric Telegram user ID. Validate authorization and membership; show confirmation. |
| `/mytasks` | `/mytasks`; `/mytasks 2` | Show tasks assigned to the caller's numeric user ID, not their username. |
| `/done` | `/done 1` | Mark a task complete, record actor/time, cancel unsent task reminders, confirm idempotently. |
| `/pending` | `/pending`; `/pending 2` | Show open and in-progress tasks, highlight overdue tasks; paginate. |
| `/deadline` | `/deadline 1 2026-12-20`; `/deadline 1 2026-12-20 18:00` | Set task due date/time. Date alone means 23:59 local time. Validate dates, show timezone and status. |
| `/link` | `/link Grabbit website https://example.com`; reply to a message containing a URL with `/link Grabbit` | Save one HTTP(S) URL and title, or extract exactly one URL from a delivered replied-to message. Duplicate URL returns the existing link ID. |
| `/links` | `/links`; `/links 2` | Show paginated link directory with title and clickable link, plus ID. |
| `/search` | `/search Grabbit`; `/search Grabbit --page 2` | Case-insensitive literal substring search across task titles/descriptions and link titles/URLs, paginated with labeled result types. |
| `/remind` | `/remind 1 2026-12-20 17:00`; `/remind 1 18:00`; `/remind 1 in 30m` | Schedule persistent task reminder. Time-only means next occurrence in workspace timezone; relative units `m`, `h`, `d`. Confirm exact scheduled date/time, target and reminder ID. |
| `/help` | `/help` | Show the actual implemented command menu, syntax and permissions, including how to save tasks from replies and address the bot explicitly. |

Auxiliary commands to complete practical workflows (also register and document):

| Command | Example / behavior |
|---|---|
| `/start` | Short welcome/help in authorized group; private/unauthorized chat receives no workspace data. |
| `/whoami` | Show caller's numeric user ID in approved group and register their member identity. Used for assignment onboarding. |
| `/members` | List known member identities, paginated; not a complete Telegram group roster. |
| `/inprogress` | `/inprogress 1` changes OPEN to IN_PROGRESS. |
| `/reopen` | `/reopen 1` reopens a DONE task. Does not silently recreate old reminders. |
| `/edit` | `/edit 1 Updated task title` updates task text (authorized only). |
| `/priority` | `/priority 1 high` sets low/normal/high. |
| `/delete` | `/delete 1` shows confirmation for authorized soft deletion. |
| `/unlink` | `/unlink 1` shows confirmation for link soft deletion. |
| `/reminders` | List upcoming reminders the caller can manage; admins can see all. |
| `/cancelreminder` | `/cancelreminder 1` cancels an unsent reminder owned by the caller or admin. |
| `/privacy` | Explain stored data, group visibility, retention and how to request export/erasure. |

Do not add undefined commands or pretend commands work when they do not. Optional future features should be listed in README but not presented as available. `/chatid` is discovery-only, not a normal workspace command. Use consistent usage errors for missing or malformed arguments. For list commands accept positive page integers, not arbitrary SQL inputs. Provide meaningful empty-state responses.

## 5. Detailed task workflows

### 5.1 Create task from command or reply

For `/task <text>` use the argument text after the command. For a reply with no task text, use `reply_to_message.text` or caption when Telegram supplies it. Reject missing/nontext content with helpful instructions. Support multi-line task descriptions, optionally derive a first-line title. Store an optional source chat/message ID only, not all surrounding conversation. Do not depend on reading arbitrary old chat history. If direct command text and reply text are both present, use explicit command text and retain the source reference. Validate lengths (suggested 1–160 chars title, 4000 chars full content). If longer input is rejected, explain how to shorten it rather than silently dropping important text.

Example response:

```text
✅ Task #1 created
Complete the Grabbit landing page
Status: Open
Assigned to: Unassigned
Priority: Normal
Deadline: Not set
Created by: Alex
```

Inline buttons: `Start`, `Complete`, `Assign`, `Set deadline`, `Details`. Buttons are real Telegram `InlineKeyboardButton`s with short callback data, never merely text. `Assign` can show paginated known members; `Set deadline` may respond with exact command syntax or use a targeted, expiring reply prompt. `Details` opens current DB state, not stale card text. Other eligible operations (edit, reopen, priority, delete with confirmation) can be available from details/commands. Do not edit another user's original message; only edit bot-owned cards if appropriate.

### 5.2 Assignment and member identity

The Bot API does not provide an arbitrary full group-member directory or a general lookup by personal username. Store known users when they issue a valid command, invoke a valid callback, or are the identified author of an explicitly replied-to message. Accept an unambiguous known `@username`, numeric ID confirmed as a known member, Telegram text_mention entity with user ID, or a reply to a person's message. Resolve usernames to numeric IDs only from the observed registry; reject ambiguous, stale or unknown mappings and offer `/whoami` or reply-based assignment. Refresh stored username/display name when that same user is observed again. Reject assignment to bots or anonymous sender_chat identities. Where Telegram permits membership verification, use `getChatMember` and reject left/kicked users; the Bot API only guarantees reliable lookup of other members when the bot is an admin, so use explicitly observed, previously authorized group interaction as the non-admin fallback and disclose that limitation. Do not claim that the known member list is complete or current for all members. Do not silently grant admin rights to solve membership resolution. Store assignee by numeric ID so changing username does not break `/mytasks`.

Notify in the group on successful assignment (safe mention if available, otherwise display name). Do not assume a bot can DM users who have not started it. Group notifications are the default.

### 5.3 Status and permissions

Allowed status values: OPEN, IN_PROGRESS, DONE, plus a soft deletion timestamp rather than a normal listable deleted status. New tasks are OPEN. Start only OPEN tasks; DONE may be reopened to OPEN. Repeated `/done` or stale repeated button presses must not create a duplicate event or notification. No updates to deleted tasks via normal commands. Store completion actor and timestamp. Reopen clears completion fields, leaves the due date intact, and does not automatically recreate canceled reminders.

Authorization matrix (chosen defaults; document them and keep policy centralized):

| Action | Authorized actor |
|---|---|
| Create task/link, list/search, view workspace tasks/links, view known members | Human member issuing a command in approved group |
| Assign/reassign, edit task text, set deadline/priority, delete task | Task creator or configured admin |
| Start/complete/reopen task | Task creator, current assignee, or configured admin |
| Create task reminder | Task creator, current assignee, or configured admin |
| Cancel reminder | Reminder creator or configured admin (task completion cancels all pending reminders automatically) |
| Delete link | Link creator or configured admin |
| Confirm destructive action | Same requesting user, still authorized at confirmation time |

A task board is shared with the authorized group; `/mytasks` is a filtered view, not confidential private output. Reject anonymous group-admin messages (no trustworthy human ID), channel posts, other groups, and private chats for workspace operations. Every callback and command must check chat, actor, object ownership and allowed transition on the server, not merely rely on the visibility of a button or command scope. For unauthorized groups/private chats, do not reveal group identity, task details, IDs, membership or private settings; a generic response or no response is acceptable.

### 5.4 Board and navigation

Use concise, mobile-readable cards and list entries. Display task ID, title, status, priority (if high/low), assignee and deadline (or Unassigned / No deadline). Highlight overdue incomplete tasks using text/icon. Paginate deterministically; sort unfinished first, then completed, priority descending, due date ascending with unset dates last, then task ID. Page size default 8; cap output under Telegram's message limits, truncating previews safely while full details remain available. Add Previous/Next and task details buttons when useful; handle page overflow/empty lists and expired callbacks gracefully. For personal lists and search results, bind navigation to the initiating user or re-evaluate the requesting user's permissions and filters; never show someone else's personal-filtered results as their own. Avoid flood/spam. Group forum topics: preserve the originating message thread ID for replies/reminders when available, but scope records to the full configured group (not separate topic workspaces). If a thread no longer exists, use a clear fallback only when appropriate and report permanent delivery errors.

## 6. Project link directory and search

Save titles and validated HTTP or HTTPS URLs. Parse the last direct URL from `/link <title> <url>` with an explicit single-URL rule (reject ambiguous multiple URLs). For reply mode, extract the one URL via Telegram message entities/text/caption if delivered; accept Telegram text_link entities when present. `/link https://example.com` may default title to hostname; `/link` with no URL/reply displays usage. Reject non-HTTP(S), malformed hosts, credentials embedded in URLs, unsafe control characters, and oversized URLs (suggest 2048 chars). Do not fetch or preview stored URLs on the backend: this is a bookmark directory, not a crawler. Disable automatic link previews in bot responses when supported, and warn users that confidential links are visible to the group. Avoid aggressive normalization that changes query values or signed URLs. Preserve original URL; for duplicate detection normalize scheme/host case only if done safely, otherwise exact trimmed string comparison is sufficient. Unique active URL per group, allowing re-add after soft delete. Save creator and timestamp. Use `InlineKeyboardButton(url=...)` for validated URLs or safely escaped textual links; include link ID and title. Never insert raw untrusted HTML/Markdown into parsed messages.

Search must use parameterized SQL, escape `%`, `_` and the escape character for literal LIKE or use a safe equivalent. Search terms of at least one non-whitespace character; cap length. Search title/description for tasks and title/URL for links, including completed tasks but not deleted records. Ensure a stable sort and distinguish Task #1 from Link #1. If case-insensitive matching is implemented using SQLite NOCASE, document its ASCII limitation or use Unicode casefolded search fields populated at write time. Prefer Unicode-friendly behavior because the group may use English and Bangla. Do not send search queries or data to any external AI service.

## 7. Deadlines, reminders and optional digest

Use timezone-aware parsing. Accept ISO dates, 24-hour times and relative time such as `in 30m`. A date alone defaults to 23:59 in workspace timezone. For `/remind <id> HH:MM`, use the next future occurrence (tomorrow if today's time has already passed). Reject invalid dates and nonexistent/ambiguous local DST times unless explicitly disambiguated. Reject new reminders in the past; allow an explicitly entered past task deadline as overdue only if the response clearly flags it. Set bounded reminder limits and per-user creation rate to prevent accidental group spam; document defaults (e.g. maximum 10 pending reminders per task, 50 per user, no more than 5 creates per minute). Explicit reminder records are independent of deadline changes; show reminder date/time separately, do not silently reschedule. If auto deadline reminders are added later, give them a distinct type and update atomically.

Persist every reminder in the database with UTC due time, group ID, task ID, creator, optional source thread, state, attempt count and next attempt time. A periodic worker should:

1. Load due PENDING reminders (including those missed while the bot was offline).
2. Atomically claim a bounded batch using transactions and a recoverable lease or equivalent. Avoid duplicate claims across concurrent code paths. A single service instance is required for polling and SQLite deployment.
3. Recheck task state and approved chat before sending. Cancel if task was completed or deleted before delivery. Serialize per-task mutations and send decisions as practical to minimize race conditions; do not promise an impossible cancellation of a message already in flight.
4. Send concise group notification with task ID, title, assignee and deadline; send to stored topic when applicable. Example: `🔔 Reminder: Task #1 — Complete landing page | Assigned to Alex | Due 20 Dec, 18:00 (Asia/Dhaka)`. For unassigned tasks mention creator where appropriate. No private messages by default.
5. Mark success and store Telegram message ID; on rate limits honor retry_after, on transient failures use bounded exponential backoff, and on permanent errors mark FAILED with sanitized reason. Recover expired claims after restart. Respect a maximum attempts policy (e.g. 8) and notify admin via documented status/logs when failures persist.

Telegram sendMessage has no general idempotency key. A crash after a successful send but before marking the database row can cause a duplicate on retry. Document at-least-once delivery semantics, use a stable reminder ID in each notification and best-effort deduplication, and do not claim mathematically guaranteed exactly-once delivery. Database state and command mutations, however, should be transactional and idempotent under repeated updates.

Optional (not a blocker): implement a configurable daily summary at local 09:00 if core is green. Default OFF. Include pending, due today, overdue, completed since last summary, and a short task list; persist date/key to avoid repeat on restart. If implemented, document toggling it and verify it with fake time. Do not send unsolicited summaries during setup. If omitted, state it as optional future work.

## 8. Database schema and persistence

Implement versioned, repeatable migrations. Use SQLite foreign keys on every connection, WAL where supported, busy timeout and parameterized queries. Use 64-bit signed integers for Telegram user and chat IDs. UTC timestamps in a single consistent sortable representation (e.g. epoch seconds). Use explicit transactions for compound writes and rollback on errors. Database path must be configurable. Use DB-level CHECK/UNIQUE constraints where practical. Use group-scoped queries and object references, even though MVP allows a single group. Avoid global lookups that leak group data. User-facing IDs may be globally increasing within this database; do not renumber records or reuse deleted IDs.

Minimum tables (names and fields may be extended without breaking behavior):

- `schema_migrations`: version, applied_at.
- `members`: chat_id, user_id (composite PK), username, display_name, first_seen_at, last_seen_at, membership_status if known; index chat_id + normalized username; avoid storing phone/email or unrelated profile details.
- `tasks`: id (integer PK), chat_id, title, description, status, priority, created_by, assigned_to nullable, due_at_utc nullable, source_message_id nullable, source_thread_id nullable, created_at_utc, updated_at_utc, completed_at_utc nullable, completed_by nullable, deleted_at_utc nullable; indexes chat/status/due and chat/assignee/status. Use version field if optimistic locking is chosen.
- `links`: id, chat_id, title, url, url_key, created_by, source_message_id nullable, created_at_utc, deleted_at_utc nullable; partial unique index on chat + url_key for active rows.
- `reminders`: id, chat_id, task_id, created_by, thread_id nullable, due_at_utc, status (PENDING/SENDING/SENT/CANCELED/FAILED), attempts, next_attempt_at_utc, claim_expires_at_utc nullable, created_at_utc, sent_at_utc nullable, sent_message_id nullable, sanitized last_error nullable; due/claim index. Use compound chat/task foreign key or equivalent validated integrity.
- `audit_events`: id, chat_id, actor_user_id nullable, action, object_type, object_id, occurred_at_utc; minimal safe metadata if necessary. No token, raw chat transcript or deleted sensitive content copies.
- `processed_updates` or equivalent: unique chat/update ID or command operation key to avoid duplicate create/assign mutations from replayed updates. Ensure dedup record and mutation commit together. Retain for a bounded period documented in README (e.g. 7 days).
- `pending_actions`: expiring, actor-bound confirmation/prompt tokens where needed (can be in memory for short-lived UX if restart invalidates safely). No persistent unbounded conversations.
- `digest_state` only if daily digest is implemented.

Implement tested, admin-operated local backup and restore procedures. Use SQLite online backup API for consistent backups while running; do not simply copy a live WAL database file. Add a CLI or script for `backup` and a safe documented restore procedure that requires the bot to be stopped, validates integrity, preserves an existing backup, and never overwrites without explicit owner confirmation. Store backup files securely, not in Git. Test restore with a temporary database. Document persistence on host reboot and container recreation.

## 9. Security, privacy and reliability requirements

- Use only the official Bot API via the maintained library. No userbot, Telegram session strings, phone login, password, OTP, API hash, user account automation or unofficial history scraping.
- Keep BotFather group privacy enabled; normal member permissions suffice. Process only recognized addressed commands, authorized callbacks and explicitly relevant replies. Do not subscribe to or store ordinary messages, contacts, private chats or attachments unrelated to an action. No bot admin requirement. If Telegram sends an irrelevant update, ignore it and avoid logging the content.
- Configured group allowlist is a hard boundary, evaluated before any data access. Only approved human IDs may perform protected operations. All lookups and changes are scoped to the approved group; verify callback message chat, actor, ID type, action, state and authorization independently. Stale IDs or callback tokens must fail harmlessly. Callback data must respect Telegram's 1–64 byte limit. Answer callback queries promptly even when rejecting. Use actor-bound expiring confirmations for deletion and prevent replay.
- Escape untrusted text in all formatted outputs (HTML escaping or plain text with no parse mode); guard against message and callback length limits. Validate all inputs, IDs, dates, URLs, page parameters and lengths. Use parameterized database queries and path validation for local admin tooling. Never evaluate input as code or shell commands. No external URL fetches.
- Use one polling process. Detect conflicting webhook or another instance (`Conflict`) and exit with a helpful sanitized diagnostic; no unsafe automated deletion of webhooks/queued updates. Handle network outages, Telegram RetryAfter, shutdown and restart cleanly. Do not discard pending updates by default. Apply conservative per-user/group rate limits to writes and reminders. Logs should contain useful event IDs and sanitized errors, not bot token, full raw updates, task descriptions, or confidential URLs.
- Implement `.gitignore` for `.env`, venv, caches, local data, SQLite/WAL/SHM files, backups, logs and coverage outputs. Use `.dockerignore`. No secrets in screenshots, examples, Git commits, generated reports, test fixtures or command-line arguments visible in process listings. Disable verbose HTTP request logging that reveals Bot API URLs. Provide token rotation and incident recovery instructions.
- Explain data policy in `/privacy` and a `PRIVACY.md` suitable for the company to customize and approve before production: what is collected, why, shared group visibility, where it is stored, who operates it, retention, deletion/export request contact, backup retention, and no third-party AI processing. Default active records retained until deleted by authorized users; soft-deleted task/link content purge after configurable 30 days (implement safe scheduled or manual admin CLI purge, document chosen method); audit/dedup/member retention should be explicit and proportionate. Provide tested admin CLI for scoped export and confirmed erasure/redaction of a user's personal data, including member identity, assignment references, audit actor identifiers, reminder ownership and user-authored content as appropriate; do not expose export in the shared chat. Explain the impact on shared company records and backup lifecycle, and require operator authorization before erasure. Document that deleting local data does not delete prior Telegram messages; admins/users may need to delete those separately under Telegram permissions. Do not claim legal compliance is guaranteed. The company owner must approve policy and host choice.

## 10. Repository structure and deliverables

Use a clean service/repository/handler separation. Suggested layout (adapt to existing repo when appropriate):

```text
telegram-company-assistant/
  company_assistant/
    __init__.py
    __main__.py                 # run / discover / backup / privacy CLI
    app.py                      # PTB construction and lifecycle
    config.py                   # settings validation and safe logging
    commands.py                 # command registry and help
    auth.py
    db.py
    models.py
    repositories/
      tasks.py
      links.py
      members.py
      reminders.py
    services/
      tasks.py
      links.py
      reminders.py
      search.py
      privacy.py
    handlers/
      tasks.py
      links.py
      members.py
      search.py
      reminders.py
      callbacks.py
      general.py
    ui.py                       # safe formatting / keyboards / pagination
    time_utils.py
    migrations/
      001_initial.sql
  tests/
    test_config.py
    test_auth.py
    test_tasks.py
    test_links.py
    test_members.py
    test_search.py
    test_reminders.py
    test_callbacks.py
    test_persistence.py
    test_privacy.py
    test_handlers.py
  .env.example
  .gitignore
  .dockerignore
  requirements.txt              # exact verified compatible dependencies
  requirements-dev.txt
  pyproject.toml                # lint/test config
  Dockerfile
  compose.yaml                  # one service, persistent data volume
  README.md                     # setup, usage, architecture, troubleshooting
  PRIVACY.md
  DEPLOYMENT.md                 # Docker and persistent Linux host instructions
  TEST_REPORT.md                # actual verification results and limits
  .github/workflows/ci.yml      # offline tests and lint, no live secrets
```

Include migration SQL in the deployed package/container. Docker image should run as non-root with a writable persistent data volume, graceful SIGTERM handling, restart policy, no published port required for polling, and no embedded token. Document database backups and permissions; pin compatible base image tag and dependencies. Do not enable deployment workflows or push/commit to an external repository without owner approval. CI runs unit/integration tests with a fake token/mocked API and does not require Telegram access.

## 11. Developer workflow and verification

The coding agent should actually execute the following equivalent workflow when supported by its environment, adjusting shell syntax and files to match its implementation:

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m ruff check .
python -m ruff format --check .
python -m pytest -q
```

README must include Windows PowerShell commands to make `.env` (`Copy-Item .env.example .env`), edit config locally, run discovery and normal bot (`python -m company_assistant`), stop with Ctrl+C, restart, and run tests. If PowerShell activation is blocked, show direct use of `.venv\Scripts\python.exe` without requiring a permanent execution-policy change. Include POSIX equivalents. Docker instructions should use `docker compose up -d --build`, `docker compose logs -f`, `docker compose restart`, and `docker compose down` without `-v`; explain `down -v` deletes the named volume. No deployment with fake values.

### Offline automated tests (mandatory, no token/network)

Use isolated temporary SQLite databases, fake time and mocked async Telegram API; avoid flaky sleeps. Verify at minimum:

- All 12 mandatory commands registered in the menu and wired to real handlers; auxiliary commands are registered consistently; callbacks routed and answered.
- A task created from direct text and from a delivered reply; missing text, multiline, invalid IDs, length limits, empty state and duplicate update replay. Repeated mutation does not duplicate records or audit entries.
- Assignment by known username, numeric ID and reply; unknown/ambiguous usernames; username changes; membership fallback and left/kicked member handling. `/mytasks` uses numeric identity.
- Permission matrix (creator, assignee, admin, unrelated member), unauthorized group/private/channel/anonymous actor, cross-chat object access, forged callback and stale confirmation. No information leakage or state mutation. Confirmation bound to initiating user, expires and cannot replay.
- Status transitions OPEN -> IN_PROGRESS -> DONE -> OPEN; repeated completion; deadline parsing and timezone conversion; priority; soft deletion; board pagination and order. Task completion/deletion cancels outstanding reminders.
- Direct/reply link save; malformed URL, unsafe scheme and embedded credentials; duplicate detection; link deletion and re-add. No HTTP fetches of bookmarks. Search case-insensitivity, special characters, injection-looking strings, Unicode behavior and pagination.
- Reminder absolute/time-only/relative scheduling; date rollover; fake time before/after due; restart recovery; missed reminders; bounded retries and retry_after; lease recovery; permanent failures; cancellation and repeated worker run behavior; document crash-window duplicate risk. Optional digest tests if implemented.
- Data survives closing/reopening connections; migrations safe on repeated boot; concurrent creates do not duplicate IDs; transaction rollback; backup restore; privacy export and confirmed erase/redaction; purge behavior if implemented.
- Safe formatting with HTML/Markdown characters, output limits, invalid callback bytes, thread handling, secret redaction and no real network calls in tests.

Add integration-style tests that exercise handlers with realistic mocked Telegram Update/Context objects and assert both the resulting database state and the bot response. Pure service tests alone are insufficient for command wiring. Use a fake bot API request adapter rather than contacting Telegram in CI. Record actual command output/test counts in `TEST_REPORT.md`; do not fabricate a pass, coverage number, Docker build, or live result. Fix failures and rerun. If a tool cannot run due to environment restrictions, document exactly what was attempted and what remains unverified.

### Live smoke test (requires token, approved TEST group and two users)

Prepare the bot for these steps; only run them when the owner authorizes that specific test group and credentials are securely available:

| # | Action | Expected result |
|---|---|---|
| 1 | Start application; verify bot identity and type `/` in approved test group | Menu includes mandatory commands; target commands address the correct bot. |
| 2 | Boss issues `/task@BotUsername Complete Grabbit landing page` | One task created; ID and inline buttons appear. |
| 3 | Second member issues `/whoami@BotUsername`, then boss assigns the task via `/assign <id> <known_user>` or a reply | Assignment succeeds; correct member sees it in `/mytasks`. |
| 4 | Boss sets deadline via `/deadline <id> YYYY-MM-DD HH:MM` and schedules `/remind <id> in 2m` | Confirmed exact local date/time; one reminder normally arrives in the test group. |
| 5 | Assignee taps Start then Complete, or uses `/done <id>` | Correct status, no remaining pending reminders; `/pending` excludes the task. |
| 6 | Reply to a text message with `/task@BotUsername` | New task created from delivered reply text; original source message untouched. |
| 7 | Save `/link Grabbit Website https://example.com`; repeat; run `/links` and `/search Grabbit` | One link record, clickable URL, matching task/link results. |
| 8 | Try unauthorized task mutation as unrelated member; issue a command in a different group/private chat | Denied or ignored without workspace data exposure. |
| 9 | Restart service; check tasks, links and pending future reminder state | Previously saved records remain; due reminder recovery works. |
| 10 | Try deleting with confirmation, including a different user tapping confirm | Only authorized initiator can confirm; deleted item hidden. |

Use test IDs produced by the bot rather than assuming `1`. Use a future date relative to test time, not an expired hard-coded date. Live test messages may be visible to test group participants; do not send them to the actual company group unless separately approved. If live testing isn't available, provide the manual checklist and explicitly mark live verification pending.

## 12. Definition of done and final handoff

Complete the implementation in milestones, but continue through all mandatory milestones without asking for needless confirmation:

1. Initialize config, app lifecycle, command registry, database migrations and authorization.
2. Implement member registry, task CRUD/status, assignments, deadlines, links and search.
3. Implement inline keyboards, pagination, confirmation handling and durable reminders.
4. Implement privacy, backup, safe logging and persistence; add Docker/deployment/CI assets.
5. Run offline tests and lint; resolve failures; run local Docker build if available; complete the README and live smoke-test checklist.

Deliver actual runnable source code, not pseudocode, empty stubs, TODO-only handlers or a second planning document. Every mandatory command must perform real work and every required path must be testable. Do not add an LLM dependency. Keep the system maintainable and lightweight for a small company.

At handoff, report:

- What was built and where the code is located.
- A command/feature completion checklist, with any explicitly optional features separated.
- Exact commands the owner should run (including Windows PowerShell), with expected outcomes.
- How to configure token, group ID, admin IDs and timezone, add bot to the group, and deploy using a persistent worker host.
- Actual tests/lint/build results; live verification status; known limitations and security/privacy decisions; any incomplete item, blocker or deviation from this specification.
- The minimum actions still required from the owner. Do not represent the bot as online unless it was actually deployed and tested.

## 13. Official reference documentation

Use these authoritative references to verify current APIs and any library-version-specific behavior; adapt implementation to the installed pinned version:

- Telegram Bot API: https://core.telegram.org/bots/api
- Command registration and command scopes: https://core.telegram.org/bots/api#setmycommands
- Telegram bot features and privacy mode: https://core.telegram.org/bots/features
- Telegram bot FAQ (message delivery, privacy and polling): https://core.telegram.org/bots/faq
- Official bot tutorial: https://core.telegram.org/bots/tutorial
- python-telegram-bot stable docs: https://docs.python-telegram-bot.org/en/stable/
- ApplicationBuilder lifecycle: https://docs.python-telegram-bot.org/en/stable/telegram.ext.applicationbuilder.html
- SQLite online backup: https://www.sqlite.org/backup.html

**Start now:** inspect the repository, implement the complete project, run the offline verification suite, and produce the handoff. Ask for the real bot token only through a secure local configuration step when the live environment is needed. The owner should be able to use this project with Telegram as the sole team-facing interface.
