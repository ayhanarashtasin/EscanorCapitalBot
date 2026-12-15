# Data & Privacy Policy Template — Company Assistant Bot

> **Owner review required:** Customize the bracketed placeholders (`[Company Name]`, `[Admin Contact]`, `[Hosting Location]`) and approve this policy before deploying the bot to your live company Telegram group. This document describes the technical privacy controls implemented in the software and does not constitute legal advice or a guarantee of statutory compliance.

---

## 1. Scope & Operator

- **Organization:** `[Company Name]`
- **Operator / Data Controller:** `[Company Owner / Designated Workspace Admin]`
- **Privacy & Deletion Contact:** `[Admin Contact — email or internal handle]`
- **Hosting Location:** `[e.g., Company-managed VPS in Singapore / Local office server]`

The bot is restricted by a hard allowlist (`ALLOWED_CHAT_ID`) to a single configured Telegram group. It does not operate in private chats, channels, or other groups.

---

## 2. What Data Is Collected and Why

The bot collects only the minimum operational data required to track tasks, project links, and reminders:

| Data Category | Fields Stored | Purpose |
|---|---|---|
| **Known Members** | Group `chat_id`, numeric Telegram `user_id`, optional `@username`, display name, first/last seen timestamps, membership status (when available) | Identify assignees reliably even if usernames change, enforce permissions, and power `/assign` and `/members`. |
| **Tasks** | Task ID, title, optional description, status, priority, creator/assignee/completer numeric IDs, optional deadline, optional source message/topic ID, timestamps | Shared company task tracking and `/search`. |
| **Project Links** | Link ID, title, validated HTTP(S) URL, creator numeric ID, optional source message ID, timestamps | Shared searchable company link directory. |
| **Reminders** | Reminder ID, linked task ID, creator numeric ID, optional topic thread ID, scheduled UTC timestamp, delivery state/attempts, sanitized error summary | Durable reminder delivery across restarts. |
| **Audit Events** | Action type (e.g. `task_created`, `task_completed`), actor numeric ID, object type/ID, timestamp, minimal non-sensitive metadata | Operational accountability without storing raw chat logs or deleted text copies. |
| **Deduplication & Confirmations** | Update operation keys (`processed_updates`), short-lived confirmation/pagination tokens (`pending_actions`) | Prevent duplicate mutations on update replay and bind delete confirmations to the requesting user. |

### What Is Explicitly NOT Collected

- **No passive message monitoring:** BotFather group privacy mode remains enabled. Ordinary group messages, reactions, stickers, voice notes, photos, files, and contacts are not subscribed to, logged, or stored.
- **No historical chat scraping:** The bot never attempts to pull or archive prior Telegram chat history.
- **No phone numbers or emails:** The bot does not request or store phone numbers, email addresses, or user credentials.
- **No third-party AI or external SaaS:** Data is never sent to any LLM, analytics service, or external SaaS platform. Saved URLs are never fetched or crawled by the backend.

---

## 3. Shared Group Visibility

Tasks, saved links, search results, and reminder notifications are posted to the shared company Telegram group and are visible to everyone in that group (including `/mytasks`, which is a filtered view posted in the group rather than a confidential private channel).

**Do not store passwords, API keys, private credentials, or confidential HR/customer secrets in task descriptions or saved links.**

---

## 4. Storage, Security & Backups

- All operational records are stored locally in a SQLite database (`DATABASE_PATH`) controlled by the company operator.
- Bot tokens are supplied exclusively via local environment secrets (`.env` or host secret manager), excluded from Git and container images, and redacted from logs and error messages.
- Local backups created with `python -m company_assistant backup` contain a point-in-time copy of the database. Store backups in encrypted or access-restricted operator storage (never in Git) and rotate/delete old backups according to `[e.g., 30-day backup retention policy]`.

---

## 5. Retention & Automatic / Admin Purge

| Record Type | Default Retention | Purge Mechanism |
|---|---|---|
| Active tasks, links, reminders | Retained until completed/canceled or deleted by an authorized user | User `/delete`, `/unlink`, `/cancelreminder` |
| Soft-deleted tasks and links | **30 days** (`SOFT_DELETE_PURGE_DAYS`, configurable) | Periodic background maintenance and manual `python -m company_assistant privacy purge` |
| Update deduplication keys (`processed_updates`) | **7 days** (`PROCESSED_UPDATES_RETENTION_DAYS`, configurable) | Periodic background maintenance and manual `privacy purge` |
| Expired/consumed confirmation tokens (`pending_actions`) | **5–30 minutes** TTL | Periodic background maintenance and manual `privacy purge` |
| Known member profiles & audit events | Retained while active in the workspace | Removed/anonymized upon admin-operated user erasure |

---

## 6. Access, Export, and Erasure Procedures

Requests for personal data export or erasure are handled **exclusively by a designated workspace admin via the local CLI**—never exposed inside the shared group chat.

### Scoped Data Export
```bash
python -m company_assistant privacy export \
  --chat-id <ALLOWED_CHAT_ID> \
  --user-id <NUMERIC_USER_ID> \
  --out ./exports/user-<NUMERIC_USER_ID>.json
```

### Confirmed Personal Data Erasure / Redaction
Operator authorization (`--confirm-erase`) is required before any erasure runs:

```bash
# Default: deletes member profile, unassigns tasks, cancels user's pending reminders,
# and clears numeric user references from tasks, links, reminders, and audit logs
# while keeping shared company tasks intact.
python -m company_assistant privacy erase \
  --chat-id <ALLOWED_CHAT_ID> \
  --user-id <NUMERIC_USER_ID> \
  --confirm-erase

# Optional: also redact titles/descriptions of tasks and soft-delete/redact links authored by the user
python -m company_assistant privacy erase \
  --chat-id <ALLOWED_CHAT_ID> \
  --user-id <NUMERIC_USER_ID> \
  --redact-authored \
  --confirm-erase
```

### Important Limitations of Erasure
1. **Shared company records:** By default, erasure removes the user's personal identity and actor links while preserving shared company task history (`created_by`/`assigned_to` become `NULL`). Pass `--redact-authored` if company policy requires redacting content authored by that individual.
2. **Existing backups:** Erasing records from the live database does not retroactively modify historical offline backup files; those files drop out according to your backup rotation schedule unless purged manually.
3. **Prior Telegram messages:** Deleting local database records **does not delete messages previously sent inside Telegram** (by the user or the bot). Group admins or users must delete prior Telegram messages separately under Telegram's own chat permissions if required.
