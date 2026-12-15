# Deployment & Operations Guide

## Why a Persistent Worker Process Is Required

This bot uses **Telegram Bot API long polling** with a **SQLite database**:
- It requires **outbound HTTPS** to `api.telegram.org` only—**no public domain, HTTP port, web server, healthcheck URL, or frontend is required**.
- **Static hosting (such as GitHub Pages) cannot run this bot.** GitHub stores source code; you need one continuously running worker process with a persistent disk volume.
- **Single-instance rule:** Run **exactly 1 replica** per `BOT_TOKEN`. Running two polling processes at once triggers Telegram `Conflict` errors and SQLite volume lock contention.

---

## Option 1: Railway Deployment (Recommended Cloud Worker)

The repository is preconfigured for Railway with [Dockerfile](Dockerfile), [entrypoint.sh](entrypoint.sh), and [railway.toml](railway.toml).

### Why This Setup Works Cleanly on Railway
- **Persistent `/data` volume:** `Dockerfile` defaults `DATABASE_PATH=/data/assistant.sqlite3` and `BACKUP_DIR=/data/backups`, and `config.py` also auto-detects `RAILWAY_VOLUME_MOUNT_PATH` if `DATABASE_PATH` is omitted.
- **Automatic volume permissions without running the bot as root:** Railway mounts persistent volumes owned by `root` (UID `0`) at runtime. [entrypoint.sh](entrypoint.sh) creates `/data` and `/data/backups`, fixes ownership to `botuser` (UID `10001`), and uses `exec setpriv` so Python runs directly as **PID 1** (non-root) and handles `SIGTERM` cleanly.
- **Zero-overlap rollouts & graceful shutdown:** [railway.toml](railway.toml) sets `numReplicas = 1`, `restartPolicyType = "ON_FAILURE"`, `restartPolicyMaxRetries = 10`, `overlapSeconds = 0`, and `drainingSeconds = 20`. On redeploy, Railway sends `SIGTERM`, waits up to 20s while the bot stops polling, cancels its background worker, runs `PRAGMA wal_checkpoint(TRUNCATE)`, and closes SQLite cleanly before starting the new container.
- **Low CPU & RAM footprint:**
  - Slim runtime-only Python 3.12 image (no dev dependencies, no web server, no APScheduler/LLM bloat).
  - Small HTTP connection pools (`connection_pool_size=4` for API calls, `2` for long polling instead of PTB's default `256`), `concurrent_updates=False`, and 30-second long-poll timeouts (`timeout=30`) to minimize idle HTTP/TLS churn.
  - Bounded SQLite memory (`cache_size = -2000` ≈ 2 MB, `mmap_size = 0`, `journal_size_limit = 4 MB`) and `MALLOC_ARENA_MAX=2` to keep container RSS well under Railway's 512 MB limit.
- **Built-in rolling SQLite backups:** Every `BACKUP_INTERVAL_HOURS` (default `24`), the background worker creates a verified online backup (`sqlite3.Connection.backup` + `PRAGMA integrity_check`) under `/data/backups/assistant-YYYYMMDDTHHMMSSZ.sqlite3` and retains the latest `BACKUP_RETENTION_COUNT` (default `7`) files so disk usage stays tiny on a 0.5 GB volume.

### Step-by-Step Railway Deployment

#### 1. Push your code safely to GitHub (never commit `.env`!)
Before pushing to GitHub, verify `.env` and local SQLite files are NOT tracked:
```powershell
git init
git status
# Confirm .env, data/, backups/, and *.sqlite3 do NOT appear in untracked/staged files!
git add .
git commit -m "Initial Telegram Company Assistant Bot"
git branch -M main
git remote add origin https://github.com/<your-org-or-user>/<your-repo>.git
git push -u origin main
```

#### 2. Create the Railway service
1. Log in to [Railway](https://railway.com) → **New Project** → **Deploy from GitHub Repo** → select your repository.
2. Railway automatically detects [Dockerfile](Dockerfile) and [railway.toml](railway.toml).
3. Do **not** generate a public domain or enable HTTP Networking/Healthcheck—this service is a background worker with outbound HTTPS only.

#### 3. Attach a persistent Volume mounted at `/data`
1. Open your service in Railway → **Volumes** (or right-click canvas → **Add Volume** attached to your bot service).
2. Set the **Mount Path** to:
   ```text
   /data
   ```
3. Verify `RAILWAY_VOLUME_MOUNT_PATH` appears as `/data` on the service.

#### 4. Configure Environment Variables in Railway (**Variables** tab)
Add the required secrets and settings in the Railway Dashboard (**never** put real tokens into GitHub):

| Variable | Example Value | Required |
|---|---|---|
| `BOT_TOKEN` | *(your `@BotFather` token)* | **Yes** |
| `ALLOWED_CHAT_ID` | `-1001234567890` *(from local `discover`)* | **Yes** |
| `ADMIN_USER_IDS` | `1495582632` *(comma-separated numeric IDs)* | **Yes** |
| `BOT_TIMEZONE` | `Asia/Dhaka` | Recommended |
| `DATABASE_PATH` | `/data/assistant.sqlite3` | Recommended *(auto-defaults when `/data` is mounted)* |
| `BACKUP_DIR` | `/data/backups` | Recommended *(auto-defaults in `Dockerfile`)* |
| `BACKUP_INTERVAL_HOURS` | `24` | Optional *(set `0` to disable)* |
| `BACKUP_RETENTION_COUNT` | `7` | Optional |
| `REMINDER_POLL_SECONDS` | `30` | Optional *(set `60` for even lower wakeups)* |
| `PAGE_SIZE` | `8` | Optional |
| `ENABLE_DAILY_DIGEST` | `false` | Optional |
| `DAILY_DIGEST_TIME` | `09:00` | Optional |
| `LOG_LEVEL` | `INFO` | Optional |

#### 5. Confirm Service Settings in Railway Dashboard
*(Railway is gradually transitioning legacy `railway.toml` Config-as-Code toward Dashboard / IaC settings. Confirm these match in **Settings → Deploy**:)*
- **Builder:** `Dockerfile` (`Dockerfile`)
- **Replicas:** `1` (never `> 1`)
- **Restart Policy:** `On Failure` (max retries `10`)
- **Overlap Seconds:** `0` and **Draining Seconds:** `20` (if shown)
- **Public Networking / Domain:** None (disabled)

#### 6. Deploy & verify in Railway Logs
Trigger a deploy and open **Deployments → View Logs**. You should see:
- `Applied database migrations: 001_initial` (first boot)
- `Authenticated as bot @<YourBotUsername> (id=...)`
- `Registered 24 commands for allowed chat_id=...`
- No `BOT_TOKEN` anywhere in logs.

Verify persistence across redeploys:
1. Create a test task (`/task Persistence check`) and link (`/link Test https://example.com`) in your approved test group.
2. Click **Redeploy** in Railway.
3. Confirm logs show `Graceful shutdown complete: SQLite WAL checkpointed and closed.` on the old deployment and clean startup on the new deployment.
4. Run `/tasks` and `/links`—your task, link, deadline, and pending reminders remain intact.

### Railway Free Usage Allowance Notes
Railway's Free plan currently provides **\$5/month of included usage credit**, **1 vCPU**, **0.5 GB RAM**, and **1 volume up to 0.5 GB** (subject to Railway's current pricing terms—always verify current limits in your Railway billing dashboard).
- **Sleep behavior:** Railway sleeps free-plan containers after 5–10 minutes with no outbound traffic. Because Telegram long polling initiates outbound HTTPS `getUpdates` requests every ~30 seconds, the worker stays awake and responsive while consuming minimal CPU/RAM (typically ~35–60 MB RSS).
- **Monitor usage:** Check Railway's **Usage** tab during your first week to confirm your continuous 24/7 RAM/CPU draw stays comfortably within your monthly \$5 allowance (or upgrade to Railway Hobby if always-on guaranteed capacity is needed).

### Backups & Restore on Railway
- **Automatic rolling backups:** Stored on the persistent volume at `/data/backups/assistant-YYYYMMDDTHHMMSSZ.sqlite3` (up to 7 snapshots by default).
- **Manual on-demand backup & off-volume copy (via Railway CLI):**
  ```bash
  # Trigger an immediate verified online backup inside the running container
  railway ssh -- python -m company_assistant backup --out /data/backups/manual-snapshot.sqlite3 --overwrite

  # Download a backup off Railway's volume to your local machine (base64 stream over SSH)
  railway ssh -- sh -c "base64 /data/backups/manual-snapshot.sqlite3" | base64 -d > ./backups/railway-snapshot.sqlite3
  ```
- **Restoring a backup on Railway:**
  1. Temporarily set a maintenance command or scale the bot service down / stop polling so no active SQLite writer holds `/data/assistant.sqlite3`.
  2. Run `restore --from /data/backups/<snapshot>.sqlite3 --confirm-restore` via `railway ssh` (it automatically verifies integrity and saves a `.pre-restore-...` backup first).
  3. Restart the bot service.

---

## Option 2: Docker Compose (Self-Hosted Server / Local Machine)

### Standard Lifecycle Commands
```bash
# Build image and start in background
docker compose up -d --build

# Follow live logs (bot token is automatically redacted)
docker compose logs -f

# Restart container cleanly
docker compose restart

# Stop and remove container WITHOUT deleting the SQLite volume
docker compose down
```

> **CRITICAL DATA WARNING:** Never run `docker compose down -v` in production! The `-v` flag **permanently deletes the `bot_data` named volume** and destroys your SQLite database and `/data/backups`.

### Backups & Restore with Docker Compose
```bash
mkdir -p ./backups
docker compose exec bot python -m company_assistant backup --out /data/backups/manual.sqlite3 --overwrite
docker cp company-assistant-bot:/data/backups/manual.sqlite3 ./backups/assistant-$(date -u +%Y%m%dT%H%M%SZ).sqlite3

# Restore (STOP the bot first!)
docker compose stop bot
docker compose run --rm -v "$(pwd)/backups:/backups:ro" bot \
  python -m company_assistant restore --from /backups/assistant-YYYYMMDDTHHMMSSZ.sqlite3 --confirm-restore
docker compose start bot
```

---

## Option 3: Persistent Linux Host (`systemd`)

1. Create a dedicated non-root service user and directories:
   ```bash
   sudo useradd --system --create-home --shell /usr/sbin/nologin companybot
   sudo mkdir -p /opt/company-assistant /var/lib/company-assistant /var/backups/company-assistant
   sudo chown -R companybot:companybot /opt/company-assistant /var/lib/company-assistant /var/backups/company-assistant
   ```
2. Install pinned requirements into a Python 3.12 virtual environment:
   ```bash
   sudo -u companybot python3.12 -m venv /opt/company-assistant/.venv
   sudo -u companybot /opt/company-assistant/.venv/bin/python -m pip install -r /opt/company-assistant/requirements.txt
   ```
3. Create `/opt/company-assistant/.env` with `chmod 600`, setting `DATABASE_PATH=/var/lib/company-assistant/assistant.sqlite3` and `BACKUP_DIR=/var/backups/company-assistant`.
4. Install `/etc/systemd/system/company-assistant.service`:
   ```ini
   [Unit]
   Description=Telegram Company Assistant Bot
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=simple
   User=companybot
   Group=companybot
   WorkingDirectory=/opt/company-assistant
   ExecStart=/opt/company-assistant/.venv/bin/python -m company_assistant --env-file /opt/company-assistant/.env
   Restart=on-failure
   RestartSec=5
   TimeoutStopSec=20
   NoNewPrivileges=true
   ProtectSystem=strict
   ReadWritePaths=/var/lib/company-assistant /var/backups/company-assistant

   [Install]
   WantedBy=multi-user.target
   ```
5. Enable and start:
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now company-assistant
   sudo journalctl -u company-assistant -f
   ```

---

## Safe Group-to-Supergroup Migration

If Telegram upgrades your regular group to a supergroup, its `chat_id` changes (e.g. `-123456` → `-100123456`). The bot intentionally refuses to silently trust the new ID. When the bot logs a migration warning:

1. Stop the bot (or temporarily pause the Railway service).
2. Run the explicit migration CLI (it creates a safety backup before touching any table):
   ```bash
   python -m company_assistant migrate-group \
     --old-chat-id -123456 \
     --new-chat-id -100123456 \
     --confirm-migrate
   ```
3. Update `ALLOWED_CHAT_ID=-100123456` in Railway Variables / `.env`.
4. Start/redeploy the bot and verify `/tasks` and `/links`.

---

## Token Rotation & Incident Recovery

If a bot token is ever exposed (pasted in a chat, screenshot, or commit):
1. Open `@BotFather` → `/mybots` → select the bot → **API Token** → **Revoke current token**.
2. Update `BOT_TOKEN` in Railway Variables (and your local gitignored `.env`).
3. Redeploy/restart the service.
4. Inspect `getWebhookInfo` if polling fails with a webhook conflict, and inspect `audit_events` in SQLite if unauthorized changes are suspected.
