-- Initial schema for Telegram Company Assistant Bot
-- All timestamps are UTC epoch seconds (64-bit signed integers).
-- All Telegram chat/user/message IDs are 64-bit signed integers.

CREATE TABLE IF NOT EXISTS members (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    username TEXT,
    username_norm TEXT,
    display_name TEXT NOT NULL,
    first_seen_at_utc INTEGER NOT NULL,
    last_seen_at_utc INTEGER NOT NULL,
    membership_status TEXT NOT NULL DEFAULT 'observed'
        CHECK (membership_status IN ('observed', 'member', 'administrator', 'creator', 'restricted', 'left', 'kicked')),
    PRIMARY KEY (chat_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_members_chat_username
    ON members (chat_id, username_norm);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 160),
    description TEXT NOT NULL DEFAULT '' CHECK (length(description) <= 4000),
    search_text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'OPEN'
        CHECK (status IN ('OPEN', 'IN_PROGRESS', 'DONE')),
    priority TEXT NOT NULL DEFAULT 'NORMAL'
        CHECK (priority IN ('LOW', 'NORMAL', 'HIGH')),
    created_by INTEGER,
    assigned_to INTEGER,
    due_at_utc INTEGER,
    source_message_id INTEGER,
    source_thread_id INTEGER,
    version INTEGER NOT NULL DEFAULT 1,
    created_at_utc INTEGER NOT NULL,
    updated_at_utc INTEGER NOT NULL,
    completed_at_utc INTEGER,
    completed_by INTEGER,
    deleted_at_utc INTEGER,
    UNIQUE (chat_id, id)
);

CREATE INDEX IF NOT EXISTS idx_tasks_chat_status_due
    ON tasks (chat_id, status, due_at_utc);

CREATE INDEX IF NOT EXISTS idx_tasks_chat_assignee_status
    ON tasks (chat_id, assigned_to, status);

CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    title TEXT NOT NULL CHECK (length(title) BETWEEN 1 AND 200),
    url TEXT NOT NULL CHECK (length(url) BETWEEN 1 AND 2048),
    url_key TEXT NOT NULL,
    search_text TEXT NOT NULL,
    created_by INTEGER,
    source_message_id INTEGER,
    created_at_utc INTEGER NOT NULL,
    deleted_at_utc INTEGER
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_links_active_unique
    ON links (chat_id, url_key)
    WHERE deleted_at_utc IS NULL;

CREATE INDEX IF NOT EXISTS idx_links_chat_created
    ON links (chat_id, created_at_utc);

CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    task_id INTEGER NOT NULL,
    created_by INTEGER,
    thread_id INTEGER,
    due_at_utc INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'PENDING'
        CHECK (status IN ('PENDING', 'SENDING', 'SENT', 'CANCELED', 'FAILED')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at_utc INTEGER NOT NULL,
    claim_expires_at_utc INTEGER,
    created_at_utc INTEGER NOT NULL,
    sent_at_utc INTEGER,
    sent_message_id INTEGER,
    last_error TEXT,
    FOREIGN KEY (chat_id, task_id) REFERENCES tasks (chat_id, id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_reminders_due
    ON reminders (status, next_attempt_at_utc, claim_expires_at_utc);

CREATE INDEX IF NOT EXISTS idx_reminders_task
    ON reminders (chat_id, task_id, status);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    actor_user_id INTEGER,
    action TEXT NOT NULL,
    object_type TEXT NOT NULL,
    object_id INTEGER,
    metadata TEXT,
    occurred_at_utc INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_audit_chat_time
    ON audit_events (chat_id, occurred_at_utc);

CREATE TABLE IF NOT EXISTS processed_updates (
    chat_id INTEGER NOT NULL,
    operation_key TEXT NOT NULL,
    result_object_id INTEGER,
    created_at_utc INTEGER NOT NULL,
    PRIMARY KEY (chat_id, operation_key)
);

CREATE INDEX IF NOT EXISTS idx_processed_updates_time
    ON processed_updates (created_at_utc);

CREATE TABLE IF NOT EXISTS pending_actions (
    token TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    actor_user_id INTEGER NOT NULL,
    action_type TEXT NOT NULL,
    target_id INTEGER,
    payload TEXT,
    expires_at_utc INTEGER NOT NULL,
    consumed_at_utc INTEGER,
    created_at_utc INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_pending_actions_expires
    ON pending_actions (expires_at_utc);

CREATE TABLE IF NOT EXISTS digest_state (
    chat_id INTEGER NOT NULL,
    digest_date TEXT NOT NULL,
    sent_at_utc INTEGER NOT NULL,
    sent_message_id INTEGER,
    PRIMARY KEY (chat_id, digest_date)
);
