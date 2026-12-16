-- Add standalone reminder support (nullable task_id + reminder note text).
-- Rebuilds `reminders` with nullable task_id while preserving existing rows and sequence IDs.

CREATE TABLE reminders_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    task_id INTEGER,
    note TEXT CHECK (note IS NULL OR length(trim(note)) BETWEEN 1 AND 500),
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
    FOREIGN KEY (chat_id, task_id) REFERENCES tasks (chat_id, id) ON DELETE CASCADE,
    CHECK ((task_id IS NOT NULL) OR (note IS NOT NULL AND length(trim(note)) > 0))
);

INSERT INTO reminders_new (
    id, chat_id, task_id, note, created_by, thread_id, due_at_utc, status,
    attempts, next_attempt_at_utc, claim_expires_at_utc, created_at_utc,
    sent_at_utc, sent_message_id, last_error
)
SELECT
    id, chat_id, task_id, NULL, created_by, thread_id, due_at_utc, status,
    attempts, next_attempt_at_utc, claim_expires_at_utc, created_at_utc,
    sent_at_utc, sent_message_id, last_error
FROM reminders;

DROP TABLE reminders;

ALTER TABLE reminders_new RENAME TO reminders;

CREATE INDEX IF NOT EXISTS idx_reminders_due
    ON reminders (status, next_attempt_at_utc, claim_expires_at_utc);

CREATE INDEX IF NOT EXISTS idx_reminders_task
    ON reminders (chat_id, task_id, status);
