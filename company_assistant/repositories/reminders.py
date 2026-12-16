from __future__ import annotations

import aiosqlite

from company_assistant.db import Database
from company_assistant.models import Reminder, ReminderStatus


def _row_to_reminder(row: aiosqlite.Row) -> Reminder:
    return Reminder(
        id=row["id"],
        chat_id=row["chat_id"],
        task_id=row["task_id"],
        note=row["note"],
        created_by=row["created_by"],
        thread_id=row["thread_id"],
        due_at_utc=row["due_at_utc"],
        status=ReminderStatus(row["status"]),
        attempts=row["attempts"],
        next_attempt_at_utc=row["next_attempt_at_utc"],
        claim_expires_at_utc=row["claim_expires_at_utc"],
        created_at_utc=row["created_at_utc"],
        sent_at_utc=row["sent_at_utc"],
        sent_message_id=row["sent_message_id"],
        last_error=row["last_error"],
    )


class ReminderLimitError(ValueError):
    """Raised when per-task or per-user pending reminder caps are reached."""


class ReminderRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create_reminder(
        self,
        *,
        chat_id: int,
        task_id: int | None = None,
        note: str | None = None,
        created_by: int,
        due_at_utc: int,
        now_ts: int,
        thread_id: int | None = None,
        max_per_task: int = 10,
        max_per_user: int = 50,
        operation_key: str | None = None,
    ) -> tuple[Reminder, bool]:
        if task_id is None and (note is None or not note.strip()):
            raise ValueError("Reminder requires either task_id or non-empty note.")

        async with self._db.transaction() as conn:
            if operation_key is not None:
                claimed, existing_id = await self._db.claim_operation_key(
                    conn, chat_id=chat_id, operation_key=operation_key, created_at_utc=now_ts
                )
                if not claimed and existing_id is not None:
                    cur = await conn.execute(
                        "SELECT * FROM reminders WHERE chat_id = ? AND id = ?",
                        (chat_id, existing_id),
                    )
                    row = await cur.fetchone()
                    if row is not None:
                        return _row_to_reminder(row), False

            if task_id is not None:
                task_cnt_cur = await conn.execute(
                    """
                    SELECT COUNT(*) AS c FROM reminders
                    WHERE chat_id = ? AND task_id = ? AND status IN ('PENDING', 'SENDING')
                    """,
                    (chat_id, task_id),
                )
                if int((await task_cnt_cur.fetchone())["c"]) >= max_per_task:
                    raise ReminderLimitError(
                        f"Task #{task_id} already has the maximum of {max_per_task} pending reminders."
                    )

            user_cnt_cur = await conn.execute(
                """
                SELECT COUNT(*) AS c FROM reminders
                WHERE chat_id = ? AND created_by = ? AND status IN ('PENDING', 'SENDING')
                """,
                (chat_id, created_by),
            )
            if int((await user_cnt_cur.fetchone())["c"]) >= max_per_user:
                raise ReminderLimitError(
                    f"You already have the maximum of {max_per_user} pending reminders. "
                    "Cancel an existing reminder with /cancelreminder first."
                )

            cur = await conn.execute(
                """
                INSERT INTO reminders (
                    chat_id, task_id, note, created_by, thread_id, due_at_utc,
                    status, attempts, next_attempt_at_utc, claim_expires_at_utc, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', 0, ?, NULL, ?)
                """,
                (chat_id, task_id, note, created_by, thread_id, due_at_utc, due_at_utc, now_ts),
            )
            reminder_id = int(cur.lastrowid)
            if operation_key is not None:
                await self._db.set_operation_result(
                    conn, chat_id=chat_id, operation_key=operation_key, result_object_id=reminder_id
                )
            audit_meta = (
                f'{{"task_id":{task_id}}}' if task_id is not None else '{"standalone":true}'
            )
            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=created_by,
                action="reminder_created",
                object_type="reminder",
                object_id=reminder_id,
                metadata=audit_meta,
                occurred_at_utc=now_ts,
            )
            row_cur = await conn.execute(
                "SELECT * FROM reminders WHERE chat_id = ? AND id = ?",
                (chat_id, reminder_id),
            )
            return _row_to_reminder(await row_cur.fetchone()), True

    async def get_reminder(self, chat_id: int, reminder_id: int) -> Reminder | None:
        cur = await self._db.conn.execute(
            "SELECT * FROM reminders WHERE chat_id = ? AND id = ?",
            (chat_id, reminder_id),
        )
        row = await cur.fetchone()
        return _row_to_reminder(row) if row is not None else None

    async def list_upcoming(
        self,
        chat_id: int,
        *,
        created_by: int | None,
        limit: int,
        offset: int,
    ) -> tuple[list[Reminder], int]:
        clauses = ["chat_id = ?", "status IN ('PENDING', 'SENDING')"]
        params: list[int] = [chat_id]
        if created_by is not None:
            clauses.append("created_by = ?")
            params.append(created_by)
        where = " AND ".join(clauses)

        cnt = await self._db.conn.execute(
            f"SELECT COUNT(*) AS c FROM reminders WHERE {where}", params
        )
        total = int((await cnt.fetchone())["c"])
        cur = await self._db.conn.execute(
            f"""
            SELECT * FROM reminders
            WHERE {where}
            ORDER BY due_at_utc ASC, id ASC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        )
        return [_row_to_reminder(r) for r in await cur.fetchall()], total

    async def list_for_task(self, chat_id: int, task_id: int) -> list[Reminder]:
        cur = await self._db.conn.execute(
            """
            SELECT * FROM reminders
            WHERE chat_id = ? AND task_id = ? AND status IN ('PENDING', 'SENDING')
            ORDER BY due_at_utc ASC, id ASC
            """,
            (chat_id, task_id),
        )
        return [_row_to_reminder(r) for r in await cur.fetchall()]

    async def cancel_reminder(
        self,
        *,
        chat_id: int,
        reminder_id: int,
        actor_user_id: int,
        now_ts: int,
    ) -> tuple[Reminder | None, bool]:
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                "SELECT * FROM reminders WHERE chat_id = ? AND id = ?",
                (chat_id, reminder_id),
            )
            row = await cur.fetchone()
            if row is None:
                return None, False
            current = _row_to_reminder(row)
            if current.status not in (ReminderStatus.PENDING, ReminderStatus.SENDING):
                return current, False

            await conn.execute(
                """
                UPDATE reminders
                SET status = 'CANCELED', claim_expires_at_utc = NULL
                WHERE chat_id = ? AND id = ? AND status IN ('PENDING', 'SENDING')
                """,
                (chat_id, reminder_id),
            )
            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=actor_user_id,
                action="reminder_canceled",
                object_type="reminder",
                object_id=reminder_id,
                occurred_at_utc=now_ts,
            )
            updated = await conn.execute(
                "SELECT * FROM reminders WHERE chat_id = ? AND id = ?",
                (chat_id, reminder_id),
            )
            return _row_to_reminder(await updated.fetchone()), True

    async def recover_expired_claims(self, now_ts: int) -> int:
        """Reset SENDING rows whose lease expired (e.g. after a crash) back to PENDING."""
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE reminders
                SET status = 'PENDING', claim_expires_at_utc = NULL
                WHERE status = 'SENDING' AND claim_expires_at_utc IS NOT NULL
                  AND claim_expires_at_utc <= ?
                """,
                (now_ts,),
            )
            return cur.rowcount

    async def claim_due_batch(
        self,
        *,
        chat_id: int,
        now_ts: int,
        lease_seconds: int = 60,
        batch_size: int = 20,
    ) -> list[Reminder]:
        """Atomically claim up to batch_size due PENDING reminders with a recoverable lease."""
        lease_until = now_ts + lease_seconds
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                """
                SELECT id FROM reminders
                WHERE chat_id = ? AND status = 'PENDING' AND next_attempt_at_utc <= ?
                ORDER BY due_at_utc ASC, id ASC
                LIMIT ?
                """,
                (chat_id, now_ts, batch_size),
            )
            ids = [int(r["id"]) for r in await cur.fetchall()]
            if not ids:
                return []

            placeholders = ",".join("?" for _ in ids)
            await conn.execute(
                f"""
                UPDATE reminders
                SET status = 'SENDING', claim_expires_at_utc = ?
                WHERE id IN ({placeholders}) AND status = 'PENDING'
                """,
                [lease_until, *ids],
            )
            claimed_cur = await conn.execute(
                f"SELECT * FROM reminders WHERE id IN ({placeholders}) AND status = 'SENDING' ORDER BY due_at_utc ASC, id ASC",
                ids,
            )
            return [_row_to_reminder(r) for r in await claimed_cur.fetchall()]

    async def mark_sent(self, reminder_id: int, *, sent_at_utc: int, sent_message_id: int) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                UPDATE reminders
                SET status = 'SENT', sent_at_utc = ?, sent_message_id = ?,
                    claim_expires_at_utc = NULL, last_error = NULL
                WHERE id = ?
                """,
                (sent_at_utc, sent_message_id, reminder_id),
            )

    async def mark_retry(
        self,
        reminder_id: int,
        *,
        attempts: int,
        next_attempt_at_utc: int,
        last_error: str,
    ) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                UPDATE reminders
                SET status = 'PENDING', attempts = ?, next_attempt_at_utc = ?,
                    claim_expires_at_utc = NULL, last_error = ?
                WHERE id = ? AND status = 'SENDING'
                """,
                (attempts, next_attempt_at_utc, last_error[:300], reminder_id),
            )

    async def mark_failed(self, reminder_id: int, *, attempts: int, last_error: str) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                UPDATE reminders
                SET status = 'FAILED', attempts = ?, claim_expires_at_utc = NULL, last_error = ?
                WHERE id = ?
                """,
                (attempts, last_error[:300], reminder_id),
            )

    async def mark_canceled_by_worker(self, reminder_id: int, *, reason: str) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                UPDATE reminders
                SET status = 'CANCELED', claim_expires_at_utc = NULL, last_error = ?
                WHERE id = ? AND status IN ('PENDING', 'SENDING')
                """,
                (reason[:300], reminder_id),
            )

    async def has_digest_sent(self, chat_id: int, digest_date: str) -> bool:
        cur = await self._db.conn.execute(
            "SELECT 1 FROM digest_state WHERE chat_id = ? AND digest_date = ?",
            (chat_id, digest_date),
        )
        return await cur.fetchone() is not None

    async def record_digest_sent(
        self,
        chat_id: int,
        digest_date: str,
        *,
        sent_at_utc: int,
        sent_message_id: int | None,
    ) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                INSERT OR IGNORE INTO digest_state (chat_id, digest_date, sent_at_utc, sent_message_id)
                VALUES (?, ?, ?, ?)
                """,
                (chat_id, digest_date, sent_at_utc, sent_message_id),
            )
