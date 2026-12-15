from __future__ import annotations

import aiosqlite

from company_assistant.db import Database
from company_assistant.models import Member


def _row_to_member(row: aiosqlite.Row) -> Member:
    return Member(
        chat_id=row["chat_id"],
        user_id=row["user_id"],
        username=row["username"],
        username_norm=row["username_norm"],
        display_name=row["display_name"],
        first_seen_at_utc=row["first_seen_at_utc"],
        last_seen_at_utc=row["last_seen_at_utc"],
        membership_status=row["membership_status"],
    )


class MemberRepository:
    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert_member(
        self,
        *,
        chat_id: int,
        user_id: int,
        username: str | None,
        display_name: str,
        now_ts: int,
        membership_status: str | None = None,
    ) -> Member:
        clean_username = username.lstrip("@").strip() if username else None
        username_norm = clean_username.lower() if clean_username else None
        initial_status = membership_status or "observed"

        async with self._db.transaction() as conn:
            if membership_status is not None:
                await conn.execute(
                    """
                    INSERT INTO members (
                        chat_id, user_id, username, username_norm, display_name,
                        first_seen_at_utc, last_seen_at_utc, membership_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id, user_id) DO UPDATE SET
                        username = excluded.username,
                        username_norm = excluded.username_norm,
                        display_name = excluded.display_name,
                        last_seen_at_utc = excluded.last_seen_at_utc,
                        membership_status = excluded.membership_status
                    """,
                    (
                        chat_id,
                        user_id,
                        clean_username,
                        username_norm,
                        display_name,
                        now_ts,
                        now_ts,
                        initial_status,
                    ),
                )
            else:
                await conn.execute(
                    """
                    INSERT INTO members (
                        chat_id, user_id, username, username_norm, display_name,
                        first_seen_at_utc, last_seen_at_utc, membership_status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'observed')
                    ON CONFLICT(chat_id, user_id) DO UPDATE SET
                        username = excluded.username,
                        username_norm = excluded.username_norm,
                        display_name = excluded.display_name,
                        last_seen_at_utc = excluded.last_seen_at_utc,
                        membership_status = CASE
                            WHEN members.membership_status IN ('left', 'kicked') THEN 'observed'
                            ELSE members.membership_status
                        END
                    """,
                    (
                        chat_id,
                        user_id,
                        clean_username,
                        username_norm,
                        display_name,
                        now_ts,
                        now_ts,
                    ),
                )
            cursor = await conn.execute(
                "SELECT * FROM members WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
            row = await cursor.fetchone()
            assert row is not None
            return _row_to_member(row)

    async def set_membership_status(
        self,
        *,
        chat_id: int,
        user_id: int,
        status: str,
        now_ts: int,
    ) -> None:
        async with self._db.transaction() as conn:
            await conn.execute(
                """
                UPDATE members
                SET membership_status = ?, last_seen_at_utc = ?
                WHERE chat_id = ? AND user_id = ?
                """,
                (status, now_ts, chat_id, user_id),
            )

    async def get_member(self, chat_id: int, user_id: int) -> Member | None:
        cursor = await self._db.conn.execute(
            "SELECT * FROM members WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        row = await cursor.fetchone()
        return _row_to_member(row) if row is not None else None

    async def get_members_by_ids(self, chat_id: int, user_ids: set[int]) -> dict[int, Member]:
        if not user_ids:
            return {}
        placeholders = ",".join("?" for _ in user_ids)
        params: list[int] = [chat_id, *sorted(user_ids)]
        cursor = await self._db.conn.execute(
            f"SELECT * FROM members WHERE chat_id = ? AND user_id IN ({placeholders})",
            params,
        )
        rows = await cursor.fetchall()
        return {row["user_id"]: _row_to_member(row) for row in rows}

    async def find_by_username(self, chat_id: int, username: str) -> list[Member]:
        norm = username.lstrip("@").strip().lower()
        if not norm:
            return []
        cursor = await self._db.conn.execute(
            """
            SELECT * FROM members
            WHERE chat_id = ? AND username_norm = ?
            ORDER BY last_seen_at_utc DESC, user_id ASC
            """,
            (chat_id, norm),
        )
        return [_row_to_member(r) for r in await cursor.fetchall()]

    async def list_members(
        self,
        chat_id: int,
        *,
        limit: int,
        offset: int,
        include_departed: bool = False,
    ) -> tuple[list[Member], int]:
        where = "chat_id = ?"
        if not include_departed:
            where += " AND membership_status NOT IN ('left', 'kicked')"
        count_cur = await self._db.conn.execute(
            f"SELECT COUNT(*) AS c FROM members WHERE {where}", (chat_id,)
        )
        total = int((await count_cur.fetchone())["c"])
        cur = await self._db.conn.execute(
            f"""
            SELECT * FROM members
            WHERE {where}
            ORDER BY display_name COLLATE NOCASE ASC, user_id ASC
            LIMIT ? OFFSET ?
            """,
            (chat_id, limit, offset),
        )
        return [_row_to_member(r) for r in await cur.fetchall()], total
