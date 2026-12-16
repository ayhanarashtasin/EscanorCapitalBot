from __future__ import annotations

import aiosqlite

from company_assistant.db import Database
from company_assistant.models import Link


def _row_to_link(row: aiosqlite.Row) -> Link:
    return Link(
        id=row["id"],
        chat_id=row["chat_id"],
        title=row["title"],
        url=row["url"],
        url_key=row["url_key"],
        created_by=row["created_by"],
        source_message_id=row["source_message_id"],
        created_at_utc=row["created_at_utc"],
        deleted_at_utc=row["deleted_at_utc"],
    )


class LinkRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def create_or_get_active(
        self,
        *,
        chat_id: int,
        title: str,
        url: str,
        url_key: str,
        created_by: int,
        now_ts: int,
        source_message_id: int | None = None,
        operation_key: str | None = None,
    ) -> tuple[Link, bool]:
        """Save a link or return the existing active link with the same url_key.

        Returns (link, created).
        """
        search_text = f"{title}\n{url}".casefold()
        async with self._db.transaction() as conn:
            if operation_key is not None:
                claimed, existing_id = await self._db.claim_operation_key(
                    conn, chat_id=chat_id, operation_key=operation_key, created_at_utc=now_ts
                )
                if not claimed and existing_id is not None:
                    cur = await conn.execute(
                        "SELECT * FROM links WHERE chat_id = ? AND id = ?",
                        (chat_id, existing_id),
                    )
                    row = await cur.fetchone()
                    if row is not None:
                        return _row_to_link(row), False

            existing_cur = await conn.execute(
                """
                SELECT * FROM links
                WHERE chat_id = ? AND url_key = ? AND deleted_at_utc IS NULL
                """,
                (chat_id, url_key),
            )
            existing_row = await existing_cur.fetchone()
            if existing_row is not None:
                existing = _row_to_link(existing_row)
                if operation_key is not None:
                    await self._db.set_operation_result(
                        conn,
                        chat_id=chat_id,
                        operation_key=operation_key,
                        result_object_id=existing.id,
                    )
                return existing, False

            cur = await conn.execute(
                """
                INSERT INTO links (
                    chat_id, title, url, url_key, search_text,
                    created_by, source_message_id, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (chat_id, title, url, url_key, search_text, created_by, source_message_id, now_ts),
            )
            link_id = int(cur.lastrowid)
            if operation_key is not None:
                await self._db.set_operation_result(
                    conn, chat_id=chat_id, operation_key=operation_key, result_object_id=link_id
                )
            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=created_by,
                action="link_created",
                object_type="link",
                object_id=link_id,
                occurred_at_utc=now_ts,
            )
            row_cur = await conn.execute(
                "SELECT * FROM links WHERE chat_id = ? AND id = ?",
                (chat_id, link_id),
            )
            return _row_to_link(await row_cur.fetchone()), True

    async def get_link(
        self,
        chat_id: int,
        link_id: int,
        *,
        include_deleted: bool = False,
    ) -> Link | None:
        where = "chat_id = ? AND id = ?"
        if not include_deleted:
            where += " AND deleted_at_utc IS NULL"
        cur = await self._db.conn.execute(f"SELECT * FROM links WHERE {where}", (chat_id, link_id))
        row = await cur.fetchone()
        return _row_to_link(row) if row is not None else None

    async def list_links(self, chat_id: int, *, limit: int, offset: int) -> tuple[list[Link], int]:
        count_cur = await self._db.conn.execute(
            "SELECT COUNT(*) AS c FROM links WHERE chat_id = ? AND deleted_at_utc IS NULL",
            (chat_id,),
        )
        total = int((await count_cur.fetchone())["c"])
        # Ascending order so newly added links always append at the bottom (1, 2, 3, ...).
        cur = await self._db.conn.execute(
            """
            SELECT * FROM links
            WHERE chat_id = ? AND deleted_at_utc IS NULL
            ORDER BY id ASC
            LIMIT ? OFFSET ?
            """,
            (chat_id, limit, offset),
        )
        return [_row_to_link(r) for r in await cur.fetchall()], total

    async def get_active_position(self, chat_id: int, link_id: int) -> int | None:
        """Return 1-based display sequence position of an active link (ORDER BY id ASC)."""
        cur = await self._db.conn.execute(
            """
            SELECT COUNT(*) AS pos FROM links
            WHERE chat_id = ? AND deleted_at_utc IS NULL AND id <= ?
              AND EXISTS (
                  SELECT 1 FROM links WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
              )
            """,
            (chat_id, link_id, chat_id, link_id),
        )
        pos = int((await cur.fetchone())["pos"])
        return pos if pos > 0 else None

    async def get_by_position(self, chat_id: int, position: int) -> Link | None:
        """Fetch active link at 1-based sequence position (ORDER BY id ASC)."""
        if position < 1:
            return None
        cur = await self._db.conn.execute(
            """
            SELECT * FROM links
            WHERE chat_id = ? AND deleted_at_utc IS NULL
            ORDER BY id ASC
            LIMIT 1 OFFSET ?
            """,
            (chat_id, position - 1),
        )
        row = await cur.fetchone()
        return _row_to_link(row) if row is not None else None

    async def count_active(self, chat_id: int) -> int:
        cur = await self._db.conn.execute(
            "SELECT COUNT(*) AS c FROM links WHERE chat_id = ? AND deleted_at_utc IS NULL",
            (chat_id,),
        )
        return int((await cur.fetchone())["c"])

    async def soft_delete_link(
        self,
        *,
        chat_id: int,
        link_id: int,
        actor_user_id: int,
        now_ts: int,
        confirmation_token: str | None = None,
    ) -> bool:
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
                    return False

            cur = await conn.execute(
                """
                UPDATE links
                SET deleted_at_utc = ?
                WHERE chat_id = ? AND id = ? AND deleted_at_utc IS NULL
                """,
                (now_ts, chat_id, link_id),
            )
            if cur.rowcount == 0:
                return False

            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=actor_user_id,
                action="link_deleted",
                object_type="link",
                object_id=link_id,
                occurred_at_utc=now_ts,
            )
            return True

    async def search_links(self, chat_id: int, escaped_like_pattern: str) -> list[Link]:
        cur = await self._db.conn.execute(
            """
            SELECT * FROM links
            WHERE chat_id = ? AND deleted_at_utc IS NULL
              AND search_text LIKE ? ESCAPE '\\'
            ORDER BY id ASC
            """,
            (chat_id, escaped_like_pattern),
        )
        return [_row_to_link(r) for r in await cur.fetchall()]
