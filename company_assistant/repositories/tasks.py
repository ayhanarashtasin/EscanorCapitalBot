from __future__ import annotations

import aiosqlite

from company_assistant.db import Database
from company_assistant.models import Task, TaskPriority, TaskStatus

_BOARD_ORDER_BY = """
    CASE WHEN status = 'DONE' THEN 1 ELSE 0 END ASC,
    CASE priority WHEN 'HIGH' THEN 0 WHEN 'NORMAL' THEN 1 ELSE 2 END ASC,
    CASE WHEN due_at_utc IS NULL THEN 1 ELSE 0 END ASC,
    due_at_utc ASC,
    id ASC
"""


def _row_to_task(row: aiosqlite.Row) -> Task:
    return Task(
        id=row["id"],
        chat_id=row["chat_id"],
        title=row["title"],
        description=row["description"],
        status=TaskStatus(row["status"]),
        priority=TaskPriority(row["priority"]),
        created_by=row["created_by"],
        assigned_to=row["assigned_to"],
        due_at_utc=row["due_at_utc"],
        source_message_id=row["source_message_id"],
        source_thread_id=row["source_thread_id"],
        version=row["version"],
        created_at_utc=row["created_at_utc"],
        updated_at_utc=row["updated_at_utc"],
        completed_at_utc=row["completed_at_utc"],
        completed_by=row["completed_by"],
        deleted_at_utc=row["deleted_at_utc"],
    )


def _make_search_text(title: str, description: str) -> str:
    return f"{title}\n{description}".casefold() if description else title.casefold()


class TaskRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create_task(
        self,
        *,
        chat_id: int,
        title: str,
        description: str,
        created_by: int,
        now_ts: int,
        source_message_id: int | None = None,
        source_thread_id: int | None = None,
        operation_key: str | None = None,
    ) -> tuple[Task, bool]:
        """Create a task atomically with optional update-replay deduplication.

        Returns (task, created). If operation_key was already processed, returns the existing task
        with created=False without inserting a duplicate task or audit event.
        """
        search_text = _make_search_text(title, description)
        async with self._db.transaction() as conn:
            if operation_key is not None:
                claimed, existing_id = await self._db.claim_operation_key(
                    conn,
                    chat_id=chat_id,
                    operation_key=operation_key,
                    created_at_utc=now_ts,
                )
                if not claimed and existing_id is not None:
                    cur = await conn.execute(
                        "SELECT * FROM tasks WHERE chat_id = ? AND id = ?",
                        (chat_id, existing_id),
                    )
                    existing_row = await cur.fetchone()
                    if existing_row is not None:
                        return _row_to_task(existing_row), False

            cursor = await conn.execute(
                """
                INSERT INTO tasks (
                    chat_id, title, description, search_text, status, priority,
                    created_by, assigned_to, due_at_utc, source_message_id, source_thread_id,
                    version, created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, 'OPEN', 'NORMAL', ?, NULL, NULL, ?, ?, 1, ?, ?)
                """,
                (
                    chat_id,
                    title,
                    description,
                    search_text,
                    created_by,
                    source_message_id,
                    source_thread_id,
                    now_ts,
                    now_ts,
                ),
            )
            task_id = int(cursor.lastrowid)
            if operation_key is not None:
                await self._db.set_operation_result(
                    conn,
                    chat_id=chat_id,
                    operation_key=operation_key,
                    result_object_id=task_id,
                )
            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=created_by,
                action="task_created",
                object_type="task",
                object_id=task_id,
                occurred_at_utc=now_ts,
            )
            row_cur = await conn.execute(
                "SELECT * FROM tasks WHERE chat_id = ? AND id = ?",
                (chat_id, task_id),
            )
            row = await row_cur.fetchone()
            assert row is not None
            return _row_to_task(row), True

    async def get_task(
        self,
        chat_id: int,
        task_id: int,
        *,
        include_deleted: bool = False,
    ) -> Task | None:
        where = "chat_id = ? AND id = ?"
        if not include_deleted:
            where += " AND deleted_at_utc IS NULL"
        cur = await self._db.conn.execute(f"SELECT * FROM tasks WHERE {where}", (chat_id, task_id))
        row = await cur.fetchone()
        return _row_to_task(row) if row is not None else None

    async def list_tasks(
        self,
        chat_id: int,
        *,
        pending_only: bool = False,
        completed_only: bool = False,
        assigned_to: int | None = None,
        limit: int,
        offset: int,
    ) -> tuple[list[Task], int]:
        clauses = ["chat_id = ?", "deleted_at_utc IS NULL"]
        params: list[int | str] = [chat_id]
        if pending_only:
            clauses.append("status IN ('OPEN', 'IN_PROGRESS')")
        elif completed_only:
            clauses.append("status = 'DONE'")
        if assigned_to is not None:
            clauses.append("assigned_to = ?")
            params.append(assigned_to)

        where = " AND ".join(clauses)
        order_by = (
            "COALESCE(completed_at_utc, updated_at_utc) DESC, id DESC"
            if completed_only
            else "id ASC"
            if pending_only
            else _BOARD_ORDER_BY
        )
        count_cur = await self._db.conn.execute(
            f"SELECT COUNT(*) AS c FROM tasks WHERE {where}", params
        )
        total = int((await count_cur.fetchone())["c"])
        cur = await self._db.conn.execute(
            f"SELECT * FROM tasks WHERE {where} ORDER BY {order_by} LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        return [_row_to_task(r) for r in await cur.fetchall()], total

    async def count_active(self, chat_id: int) -> int:
        cur = await self._db.conn.execute(
            """
            SELECT COUNT(*) AS c FROM tasks
            WHERE chat_id = ? AND deleted_at_utc IS NULL AND status IN ('OPEN', 'IN_PROGRESS')
            """,
            (chat_id,),
        )
        return int((await cur.fetchone())["c"])

    async def get_active_position(self, chat_id: int, task_id: int) -> int | None:
        """Return 1-based display sequence position of an active task (ORDER BY id ASC)."""
        cur = await self._db.conn.execute(
            """
            SELECT COUNT(*) AS pos FROM tasks
            WHERE chat_id = ? AND deleted_at_utc IS NULL
              AND status IN ('OPEN', 'IN_PROGRESS') AND id <= ?
              AND EXISTS (
                  SELECT 1 FROM tasks
                  WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
                    AND status IN ('OPEN', 'IN_PROGRESS')
              )
            """,
            (chat_id, task_id, chat_id, task_id),
        )
        pos = int((await cur.fetchone())["pos"])
        return pos if pos > 0 else None

    async def get_by_position(self, chat_id: int, position: int) -> Task | None:
        """Fetch active task at 1-based sequence position (ORDER BY id ASC)."""
        if position < 1:
            return None
        cur = await self._db.conn.execute(
            """
            SELECT * FROM tasks
            WHERE chat_id = ? AND deleted_at_utc IS NULL AND status IN ('OPEN', 'IN_PROGRESS')
            ORDER BY id ASC
            LIMIT 1 OFFSET ?
            """,
            (chat_id, position - 1),
        )
        row = await cur.fetchone()
        return _row_to_task(row) if row is not None else None

    async def get_active_positions(self, chat_id: int) -> dict[int, int]:
        """Map active task DB IDs to their 1-based display numbers (ORDER BY id ASC)."""
        cur = await self._db.conn.execute(
            """
            SELECT id FROM tasks
            WHERE chat_id = ? AND deleted_at_utc IS NULL AND status IN ('OPEN', 'IN_PROGRESS')
            ORDER BY id ASC
            """,
            (chat_id,),
        )
        return {int(row["id"]): idx for idx, row in enumerate(await cur.fetchall(), start=1)}

    async def assign_task(
        self,
        *,
        chat_id: int,
        task_id: int,
        assignee_user_id: int,
        actor_user_id: int,
        now_ts: int,
        operation_key: str | None = None,
    ) -> tuple[Task | None, bool]:
        async with self._db.transaction() as conn:
            if operation_key is not None:
                claimed, _ = await self._db.claim_operation_key(
                    conn, chat_id=chat_id, operation_key=operation_key, created_at_utc=now_ts
                )
                if not claimed:
                    cur = await conn.execute(
                        "SELECT * FROM tasks WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL",
                        (chat_id, task_id),
                    )
                    row = await cur.fetchone()
                    return (_row_to_task(row) if row else None), False

            cur = await conn.execute(
                "SELECT * FROM tasks WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL",
                (chat_id, task_id),
            )
            row = await cur.fetchone()
            if row is None:
                return None, False
            current = _row_to_task(row)
            if current.assigned_to == assignee_user_id:
                return current, False

            await conn.execute(
                """
                UPDATE tasks
                SET assigned_to = ?, updated_at_utc = ?, version = version + 1
                WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
                """,
                (assignee_user_id, now_ts, chat_id, task_id),
            )
            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=actor_user_id,
                action="task_assigned",
                object_type="task",
                object_id=task_id,
                metadata=f'{{"assigned_to":{assignee_user_id}}}',
                occurred_at_utc=now_ts,
            )
            updated = await conn.execute(
                "SELECT * FROM tasks WHERE chat_id = ? AND id = ?",
                (chat_id, task_id),
            )
            return _row_to_task(await updated.fetchone()), True

    async def set_status(
        self,
        *,
        chat_id: int,
        task_id: int,
        new_status: TaskStatus,
        actor_user_id: int,
        now_ts: int,
    ) -> tuple[Task | None, bool, int]:
        """Transition task status atomically.

        Returns (task, changed, canceled_reminders_count).
        """
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                "SELECT * FROM tasks WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL",
                (chat_id, task_id),
            )
            row = await cur.fetchone()
            if row is None:
                return None, False, 0

            current = _row_to_task(row)
            if current.status == new_status:
                return current, False, 0

            canceled_reminders = 0
            if new_status == TaskStatus.DONE:
                await conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'DONE', completed_at_utc = ?, completed_by = ?,
                        updated_at_utc = ?, version = version + 1
                    WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
                    """,
                    (now_ts, actor_user_id, now_ts, chat_id, task_id),
                )
                rem_cur = await conn.execute(
                    """
                    UPDATE reminders
                    SET status = 'CANCELED', claim_expires_at_utc = NULL
                    WHERE chat_id = ? AND task_id = ? AND status IN ('PENDING', 'SENDING')
                    """,
                    (chat_id, task_id),
                )
                canceled_reminders = rem_cur.rowcount
                action = "task_completed"
            elif new_status == TaskStatus.OPEN:
                # Reopen clears completion fields, keeps due_at_utc intact, does NOT recreate reminders.
                await conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'OPEN', completed_at_utc = NULL, completed_by = NULL,
                        updated_at_utc = ?, version = version + 1
                    WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
                    """,
                    (now_ts, chat_id, task_id),
                )
                action = "task_reopened"
            else:
                await conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'IN_PROGRESS', updated_at_utc = ?, version = version + 1
                    WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
                    """,
                    (now_ts, chat_id, task_id),
                )
                action = "task_started"

            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=actor_user_id,
                action=action,
                object_type="task",
                object_id=task_id,
                occurred_at_utc=now_ts,
            )
            updated = await conn.execute(
                "SELECT * FROM tasks WHERE chat_id = ? AND id = ?",
                (chat_id, task_id),
            )
            return _row_to_task(await updated.fetchone()), True, canceled_reminders

    async def complete_tasks(
        self,
        *,
        chat_id: int,
        task_ids: list[int],
        actor_user_id: int,
        now_ts: int,
    ) -> tuple[list[Task], int]:
        """Atomically move the given active tasks to DONE (archive) and cancel their reminders."""
        if not task_ids:
            return [], 0
        placeholders = ",".join("?" for _ in task_ids)
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                f"""
                SELECT * FROM tasks
                WHERE chat_id = ? AND id IN ({placeholders})
                  AND deleted_at_utc IS NULL AND status IN ('OPEN', 'IN_PROGRESS')
                ORDER BY id ASC
                """,
                [chat_id, *task_ids],
            )
            to_clear = [_row_to_task(r) for r in await cur.fetchall()]
            if not to_clear:
                return [], 0

            clear_ids = [t.id for t in to_clear]
            clear_ph = ",".join("?" for _ in clear_ids)
            await conn.execute(
                f"""
                UPDATE tasks
                SET status = 'DONE', completed_at_utc = ?, completed_by = ?,
                    updated_at_utc = ?, version = version + 1
                WHERE chat_id = ? AND id IN ({clear_ph})
                  AND deleted_at_utc IS NULL AND status IN ('OPEN', 'IN_PROGRESS')
                """,
                [now_ts, actor_user_id, now_ts, chat_id, *clear_ids],
            )
            rem_cur = await conn.execute(
                f"""
                UPDATE reminders
                SET status = 'CANCELED', claim_expires_at_utc = NULL
                WHERE chat_id = ? AND task_id IN ({clear_ph})
                  AND status IN ('PENDING', 'SENDING')
                """,
                [chat_id, *clear_ids],
            )
            for tid in clear_ids:
                await self._db.record_audit(
                    conn,
                    chat_id=chat_id,
                    actor_user_id=actor_user_id,
                    action="task_completed",
                    object_type="task",
                    object_id=tid,
                    metadata='{"bulk":"cleartasks"}',
                    occurred_at_utc=now_ts,
                )
            return to_clear, rem_cur.rowcount

    async def set_deadline(
        self,
        *,
        chat_id: int,
        task_id: int,
        due_at_utc: int,
        actor_user_id: int,
        now_ts: int,
    ) -> Task | None:
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE tasks
                SET due_at_utc = ?, updated_at_utc = ?, version = version + 1
                WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
                """,
                (due_at_utc, now_ts, chat_id, task_id),
            )
            if cur.rowcount == 0:
                return None
            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=actor_user_id,
                action="task_deadline_set",
                object_type="task",
                object_id=task_id,
                occurred_at_utc=now_ts,
            )
            row_cur = await conn.execute(
                "SELECT * FROM tasks WHERE chat_id = ? AND id = ?",
                (chat_id, task_id),
            )
            return _row_to_task(await row_cur.fetchone())

    async def edit_text(
        self,
        *,
        chat_id: int,
        task_id: int,
        title: str,
        description: str,
        actor_user_id: int,
        now_ts: int,
    ) -> Task | None:
        search_text = _make_search_text(title, description)
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                """
                UPDATE tasks
                SET title = ?, description = ?, search_text = ?,
                    updated_at_utc = ?, version = version + 1
                WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
                """,
                (title, description, search_text, now_ts, chat_id, task_id),
            )
            if cur.rowcount == 0:
                return None
            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=actor_user_id,
                action="task_edited",
                object_type="task",
                object_id=task_id,
                occurred_at_utc=now_ts,
            )
            row_cur = await conn.execute(
                "SELECT * FROM tasks WHERE chat_id = ? AND id = ?",
                (chat_id, task_id),
            )
            return _row_to_task(await row_cur.fetchone())

    async def set_priority(
        self,
        *,
        chat_id: int,
        task_id: int,
        priority: TaskPriority,
        actor_user_id: int,
        now_ts: int,
    ) -> tuple[Task | None, bool]:
        async with self._db.transaction() as conn:
            cur = await conn.execute(
                "SELECT * FROM tasks WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL",
                (chat_id, task_id),
            )
            row = await cur.fetchone()
            if row is None:
                return None, False
            current = _row_to_task(row)
            if current.priority == priority:
                return current, False
            await conn.execute(
                """
                UPDATE tasks
                SET priority = ?, updated_at_utc = ?, version = version + 1
                WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
                """,
                (priority.value, now_ts, chat_id, task_id),
            )
            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=actor_user_id,
                action="task_priority_set",
                object_type="task",
                object_id=task_id,
                metadata=f'{{"priority":"{priority.value}"}}',
                occurred_at_utc=now_ts,
            )
            updated = await conn.execute(
                "SELECT * FROM tasks WHERE chat_id = ? AND id = ?",
                (chat_id, task_id),
            )
            return _row_to_task(await updated.fetchone()), True

    async def soft_delete_task(
        self,
        *,
        chat_id: int,
        task_id: int,
        actor_user_id: int,
        now_ts: int,
        confirmation_token: str | None = None,
    ) -> tuple[bool, int]:
        """Soft-delete a task and cancel pending reminders atomically.

        If confirmation_token is provided, consumes it atomically inside the same transaction.
        Returns (deleted, canceled_reminders_count).
        """
        async with self._db.transaction() as conn:
            if confirmation_token is not None:
                consumed = await self._db.consume_pending_action(
                    conn,
                    token=confirmation_token,
                    chat_id=chat_id,
                    actor_user_id=actor_user_id,
                    now_ts=now_ts,
                )
                if not consumed:
                    return False, 0

            cur = await conn.execute(
                """
                UPDATE tasks
                SET deleted_at_utc = ?, updated_at_utc = ?, version = version + 1
                WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
                """,
                (now_ts, now_ts, chat_id, task_id),
            )
            if cur.rowcount == 0:
                return False, 0

            rem_cur = await conn.execute(
                """
                UPDATE reminders
                SET status = 'CANCELED', claim_expires_at_utc = NULL
                WHERE chat_id = ? AND task_id = ? AND status IN ('PENDING', 'SENDING')
                """,
                (chat_id, task_id),
            )
            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=actor_user_id,
                action="task_deleted",
                object_type="task",
                object_id=task_id,
                occurred_at_utc=now_ts,
            )
            return True, rem_cur.rowcount

    async def search_tasks(self, chat_id: int, escaped_like_pattern: str) -> list[Task]:
        cur = await self._db.conn.execute(
            f"""
            SELECT * FROM tasks
            WHERE chat_id = ? AND deleted_at_utc IS NULL
              AND search_text LIKE ? ESCAPE '\\'
            ORDER BY {_BOARD_ORDER_BY}
            """,
            (chat_id, escaped_like_pattern),
        )
        return [_row_to_task(r) for r in await cur.fetchall()]

    async def digest_summary(
        self,
        chat_id: int,
        *,
        now_ts: int,
        day_start_utc: int,
        day_end_utc: int,
        since_utc: int,
        top_limit: int = 5,
    ) -> dict[str, object]:
        cur_pending = await self._db.conn.execute(
            """
            SELECT COUNT(*) AS c FROM tasks
            WHERE chat_id = ? AND deleted_at_utc IS NULL AND status IN ('OPEN', 'IN_PROGRESS')
            """,
            (chat_id,),
        )
        pending_count = int((await cur_pending.fetchone())["c"])

        cur_overdue = await self._db.conn.execute(
            """
            SELECT COUNT(*) AS c FROM tasks
            WHERE chat_id = ? AND deleted_at_utc IS NULL
              AND status IN ('OPEN', 'IN_PROGRESS')
              AND due_at_utc IS NOT NULL AND due_at_utc < ?
            """,
            (chat_id, now_ts),
        )
        overdue_count = int((await cur_overdue.fetchone())["c"])

        cur_due_today = await self._db.conn.execute(
            """
            SELECT COUNT(*) AS c FROM tasks
            WHERE chat_id = ? AND deleted_at_utc IS NULL
              AND status IN ('OPEN', 'IN_PROGRESS')
              AND due_at_utc IS NOT NULL AND due_at_utc >= ? AND due_at_utc < ?
            """,
            (chat_id, day_start_utc, day_end_utc),
        )
        due_today_count = int((await cur_due_today.fetchone())["c"])

        cur_completed = await self._db.conn.execute(
            """
            SELECT COUNT(*) AS c FROM tasks
            WHERE chat_id = ? AND deleted_at_utc IS NULL
              AND status = 'DONE' AND completed_at_utc IS NOT NULL AND completed_at_utc >= ?
            """,
            (chat_id, since_utc),
        )
        completed_recent = int((await cur_completed.fetchone())["c"])

        top_tasks, _ = await self.list_tasks(chat_id, pending_only=True, limit=top_limit, offset=0)
        return {
            "pending": pending_count,
            "overdue": overdue_count,
            "due_today": due_today_count,
            "completed_recent": completed_recent,
            "top_tasks": top_tasks,
        }
