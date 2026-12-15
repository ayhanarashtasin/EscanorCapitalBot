# Verification & Test Report

**Date:** 2026-12-15  
**Host OS:** Windows (PowerShell 5.1)  
**Python Runtime:** Python 3.12.15 (`.venv`)  
**Pinned Core Dependencies:** `python-telegram-bot==22.8`, `aiosqlite==0.22.1`, `python-dotenv==1.2.4`, `tzdata==2026.6`, `pytest==9.2.0`, `pytest-asyncio==1.5.0`, `ruff==0.17.7`

---

## 1. Automated Offline Checks (Executed)

All offline tests use isolated temporary SQLite databases, deterministic fake time (`FakeClock`), and an offline `FakeTelegramRequest(BaseRequest)` Bot API adapter with **zero real network calls**.

| Check | Exact Command | Exit Code | Actual Result |
|---|---|---|---|
| Lint | `.\.venv\Scripts\python.exe -m ruff check .` | `0` | `All checks passed!` |
| Formatting | `.\.venv\Scripts\python.exe -m ruff format --check .` | `0` | `46 files already formatted` |
| Offline Test Suite | `.\.venv\Scripts\python.exe -m pytest -q` | `0` | **`69 passed`** (`0 failed`, 2 PTB `RetryAfter` future-timedelta deprecation warnings in `1.03s`) |
| Compose Validation | `docker compose config --quiet` | `0` | `compose.yaml` validated cleanly against local `.env` |

### Test Suite Coverage Summary (69 tests across 11 modules)

- `tests/test_config.py` (23 tests): valid settings parsing, token redaction in `Settings.__repr__`, fail-closed validation on missing/invalid `BOT_TOKEN`, missing/positive/invalid `ALLOWED_CHAT_ID`, invalid `ADMIN_USER_IDS`, invalid IANA `BOT_TIMEZONE`, bounds on `PAGE_SIZE`/`REMINDER_POLL_SECONDS`/`DAILY_DIGEST_TIME`/`LOG_LEVEL`/`BACKUP_INTERVAL_HOURS`/`BACKUP_RETENTION_COUNT`, discovery/CLI optional modes, `RAILWAY_VOLUME_MOUNT_PATH` auto-detection for `/data`, `railway.toml` schema validation, and `sanitize_secret` + `TokenRedactingFilter` log redaction.
- `tests/test_auth.py` (3 tests): group allowlist hard boundary (approved group vs wrong group, private chat, channel post, anonymous admin `sender_chat` / `1087968824`, bots, cross-chat callbacks), full centralized permission matrix (creator, assignee, admin, unrelated member), and sliding-window `RateLimiter`.
- `tests/test_tasks.py` (5 tests): direct & multiline task validation (1–160 char title, 4000 char full text), timezone & DST nonexistent/ambiguous/disambiguated deadline parsing (`Asia/Dhaka` and `America/New_York`), full lifecycle (`OPEN -> IN_PROGRESS -> DONE -> OPEN`), idempotent completion & replay deduplication (`processed_updates`), automatic reminder cancellation on completion, overdue flagging, deterministic board sort/pagination/overflow, and soft-delete immutability.
- `tests/test_members.py` (2 tests): username changes preserving numeric-ID `/mytasks`, ambiguous username detection, numeric ID disambiguation, `getChatMember` rejection of `left`/`kicked` users, and non-admin fallback when `getChatMember` is unavailable.
- `tests/test_links.py` (14 tests): unsafe scheme/credential/control-char/oversized/malformed URL rejection, preservation of case-sensitive/signed query strings, single-URL rule, hostname title fallback, duplicate detection returning existing Link ID, soft delete & re-add, and explicit assertion that zero external HTTP calls occur.
- `tests/test_search.py` (1 test): case-insensitive Unicode/Bangla search across tasks (open & completed) and links (excluding deleted), literal escaping of SQLite LIKE wildcards (`%`, `_`, `\`), SQL-injection-looking query safety, `Task #` vs `Link #` distinction, and input/page bounds.
- `tests/test_reminders.py` (5 tests): relative (`in 30m`/`2h`/`1d`), time-only rollover, absolute & past rejection, durable SQLite delivery & restart recovery of missed reminders, no duplicates on repeat worker ticks, expired lease recovery after simulated crash, `RetryAfter` honor, exponential backoff & max-attempts (8) failure, token redaction in `last_error`, thread-not-found fallback, permanent `Forbidden` failure, rate/per-task caps, and optional daily digest with fake time.
- `tests/test_callbacks.py` (5 tests): 64-byte callback length guard, inline buttons (`Start`, `Complete`, `Reopen`, `Assign` picker, `Set deadline` targeted reply prompt, priority, `Details`, `noop`), unauthorized/forged/oversized/wrong-chat callback safety & prompt answers, actor-bound confirmation expiry/no-replay/revoked-authorization recheck, and actor-bound pagination for `/mytasks` and `/search`.
- `tests/test_persistence.py` (4 tests): persistence across close/reopen with WAL checkpoint on shutdown, idempotent migrations, concurrent task creation serialization, compound `(chat_id, task_id)` FK enforcement, transaction rollback, live WAL online backup & confirmed integrity-checked restore with pre-restore backup, scheduled rolling backups with retention pruning (`run_scheduled_backup`), explicit group-to-supergroup migration, and end-to-end `company_assistant.__main__.main` CLI verification (`backup`, `restore`, `privacy export|erase|purge`).
- `tests/test_privacy.py` (1 test): `/privacy` notice, scoped admin export, confirmation-gated personal data erasure + optional `--redact-authored`, and 30-day soft-delete / 7-day update-key retention purge.
- `tests/test_handlers.py` (6 tests): `post_init` command menu registration scoped strictly to `BotCommandScopeChat(ALLOWED_CHAT_ID)` covering all 24 commands (12 mandatory + 12 auxiliary, excluding `/chatid`), refusing to auto-delete an active webhook, end-to-end command workflows across all commands (including reply-to-text, reply-to-caption, direct+reply, `TEXT_MENTION`, `TEXT_LINK`, HTML escaping, forum topic thread preservation, and update replay), unauthorized chat isolation, discovery-mode isolation (`/chatid@<bot>` only, zero DB/menu/sendMessage calls), and `Conflict` error handler clean stop with token redaction.

---

## 2. Read-Only Bot Token Sanity Check (Executed)

A single read-only Telegram Bot API check (`getMe`, `getWebhookInfo`, `getMyCommands`) was executed using the local `.env` token. **No messages were sent, no commands were modified, no updates were polled, and no group was contacted.**

- `BOT_ID`: `9012112425`
- `BOT_USERNAME`: `@EscanorCapitalBot`
- `CAN_JOIN_GROUPS`: `True`
- `PRIVACY_MODE_ENABLED`: `True`
- `WEBHOOK_ACTIVE`: `False`
- `DEFAULT_COMMANDS_COUNT`: `0`

---

## 3. Unverified / Pending Items

1. **Local Docker Image Build (`docker build` / `docker compose build`):**
   - **Attempted:** Checked Docker daemon via `docker info`.
   - **Blocker:** Docker CLI (`29.6.1`) and Docker Compose (`v5.2.0`) are installed and `docker compose config --quiet` passed, but the Docker Desktop daemon (`//./pipe/dockerDesktopLinuxEngine`) was not running in this environment.
   - **Next step:** Start Docker Desktop (or run on a Linux host with Docker Engine) and execute `docker compose build` (or `docker compose up -d --build` once `ALLOWED_CHAT_ID` is configured in `.env`).
2. **Live 10-Step Group Smoke Test:**
   - **Status:** **Pending** owner authorization and test-group `ALLOWED_CHAT_ID`.
   - **Why:** `ALLOWED_CHAT_ID` is intentionally blank in `.env` until the owner adds `@EscanorCapitalBot` to a test group and runs `python -m company_assistant discover` + `/chatid@EscanorCapitalBot`, and per specification no test messages were sent to any live Telegram group.
   - **Next step:** Follow the 10-step live smoke-test checklist in `README.md` inside an approved test group with two users before moving to the production company group.
