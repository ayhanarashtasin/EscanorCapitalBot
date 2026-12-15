from __future__ import annotations

import asyncio
import contextlib
import secrets
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from company_assistant.models import PendingAction

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def _split_sql_statements(sql: str) -> list[str]:
    """Split a SQL migration script into individual statements using stdlib sqlite3 parser."""
    statements: list[str] = []
    buffer: list[str] = []
    for line in sql.splitlines(keepends=True):
        buffer.append(line)
        chunk = "".join(buffer)
        if sqlite3.complete_statement(chunk):
            stripped = chunk.strip()
            if stripped:
                statements.append(stripped)
            buffer.clear()
    leftover = "".join(buffer).strip()
    if leftover:
        # Ignore comment-only trailing fragments.
        non_comment = [
            ln for ln in leftover.splitlines() if ln.strip() and not ln.strip().startswith("--")
        ]
        if non_comment:
            statements.append(leftover)
    return statements


class Database:
    """Async SQLite wrapper with WAL, foreign keys, explicit transactions, and migrations."""

    def __init__(self, path: Path | str) -> None:
        self._path_str = str(path)
        self._path = None if self._path_str == ":memory:" else Path(path)
        self._conn: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected. Call connect() first.")
        return self._conn

    async def connect(self) -> None:
        if self._conn is not None:
            return
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._path_str, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys = ON;")
        await conn.execute("PRAGMA busy_timeout = 5000;")
        if self._path is not None:
            await conn.execute("PRAGMA journal_mode = WAL;")
            await conn.execute("PRAGMA synchronous = NORMAL;")
            # Keep RAM and WAL footprint bounded on constrained containers (e.g. Railway 512MB/0.5GB).
            await conn.execute("PRAGMA cache_size = -2000;")
            await conn.execute("PRAGMA mmap_size = 0;")
            await conn.execute("PRAGMA journal_size_limit = 4194304;")
        self._conn = conn

    async def close(self) -> None:
        if self._conn is not None:
            if self._path is not None:
                with contextlib.suppress(Exception):
                    await self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            await self._conn.close()
            self._conn = None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Acquire exclusive write lock and wrap operations in BEGIN IMMEDIATE / COMMIT / ROLLBACK."""
        async with self._write_lock:
            conn = self.conn
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
            except BaseException:
                await conn.execute("ROLLBACK;")
                raise
            else:
                await conn.execute("COMMIT;")

    async def migrate(self, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
        """Apply all pending versioned SQL migrations atomically. Returns applied versions."""
        applied_now: list[str] = []
        async with self.transaction() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    applied_at_utc INTEGER NOT NULL
                )
                """
            )
            cursor = await conn.execute("SELECT version FROM schema_migrations")
            existing = {row["version"] for row in await cursor.fetchall()}

            migration_files = sorted(migrations_dir.glob("*.sql"))
            now_ts = int(datetime.now(UTC).timestamp())
            for sql_file in migration_files:
                version = sql_file.stem
                if version in existing:
                    continue
                sql_text = sql_file.read_text(encoding="utf-8")
                for stmt in _split_sql_statements(sql_text):
                    await conn.execute(stmt)
                await conn.execute(
                    "INSERT INTO schema_migrations (version, applied_at_utc) VALUES (?, ?)",
                    (version, now_ts),
                )
                applied_now.append(version)
        return applied_now

    async def applied_migrations(self) -> list[str]:
        cursor = await self.conn.execute(
            "SELECT version FROM schema_migrations ORDER BY version ASC"
        )
        return [row["version"] for row in await cursor.fetchall()]

    async def record_audit(
        self,
        conn: aiosqlite.Connection,
        *,
        chat_id: int,
        actor_user_id: int | None,
        action: str,
        object_type: str,
        object_id: int | None,
        occurred_at_utc: int,
        metadata: str | None = None,
    ) -> None:
        await conn.execute(
            """
            INSERT INTO audit_events (
                chat_id, actor_user_id, action, object_type, object_id, metadata, occurred_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (chat_id, actor_user_id, action, object_type, object_id, metadata, occurred_at_utc),
        )

    async def claim_operation_key(
        self,
        conn: aiosqlite.Connection,
        *,
        chat_id: int,
        operation_key: str,
        created_at_utc: int,
    ) -> tuple[bool, int | None]:
        """Atomically record a deduplication key inside the active transaction.

        Returns (True, None) if newly claimed, or (False, existing_result_object_id) if replayed.
        """
        cursor = await conn.execute(
            """
            INSERT OR IGNORE INTO processed_updates (chat_id, operation_key, created_at_utc)
            VALUES (?, ?, ?)
            """,
            (chat_id, operation_key, created_at_utc),
        )
        if cursor.rowcount == 1:
            return True, None
        existing = await conn.execute(
            """
            SELECT result_object_id FROM processed_updates
            WHERE chat_id = ? AND operation_key = ?
            """,
            (chat_id, operation_key),
        )
        row = await existing.fetchone()
        return False, (
            int(row["result_object_id"]) if row and row["result_object_id"] is not None else None
        )

    async def set_operation_result(
        self,
        conn: aiosqlite.Connection,
        *,
        chat_id: int,
        operation_key: str,
        result_object_id: int,
    ) -> None:
        await conn.execute(
            """
            UPDATE processed_updates
            SET result_object_id = ?
            WHERE chat_id = ? AND operation_key = ?
            """,
            (result_object_id, chat_id, operation_key),
        )

    async def create_pending_action(
        self,
        *,
        chat_id: int,
        actor_user_id: int,
        action_type: str,
        target_id: int | None,
        payload: str | None,
        now_ts: int,
        ttl_seconds: int = 300,
    ) -> PendingAction:
        token = secrets.token_urlsafe(9)  # 12 ASCII chars; fits easily in 64-byte callbacks
        expires_at = now_ts + ttl_seconds
        async with self.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO pending_actions (
                    token, chat_id, actor_user_id, action_type, target_id,
                    payload, expires_at_utc, consumed_at_utc, created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    token,
                    chat_id,
                    actor_user_id,
                    action_type,
                    target_id,
                    payload,
                    expires_at,
                    now_ts,
                ),
            )
        return PendingAction(
            token=token,
            chat_id=chat_id,
            actor_user_id=actor_user_id,
            action_type=action_type,
            target_id=target_id,
            payload=payload,
            expires_at_utc=expires_at,
            consumed_at_utc=None,
            created_at_utc=now_ts,
        )

    async def get_pending_action(self, token: str, *, chat_id: int) -> PendingAction | None:
        cursor = await self.conn.execute(
            """
            SELECT token, chat_id, actor_user_id, action_type, target_id,
                   payload, expires_at_utc, consumed_at_utc, created_at_utc
            FROM pending_actions
            WHERE token = ? AND chat_id = ?
            """,
            (token, chat_id),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return PendingAction(
            token=row["token"],
            chat_id=row["chat_id"],
            actor_user_id=row["actor_user_id"],
            action_type=row["action_type"],
            target_id=row["target_id"],
            payload=row["payload"],
            expires_at_utc=row["expires_at_utc"],
            consumed_at_utc=row["consumed_at_utc"],
            created_at_utc=row["created_at_utc"],
        )

    async def find_pending_action_by_payload(
        self,
        *,
        chat_id: int,
        actor_user_id: int,
        action_type: str,
        payload: str,
        now_ts: int,
    ) -> PendingAction | None:
        cursor = await self.conn.execute(
            """
            SELECT token, chat_id, actor_user_id, action_type, target_id,
                   payload, expires_at_utc, consumed_at_utc, created_at_utc
            FROM pending_actions
            WHERE chat_id = ? AND actor_user_id = ? AND action_type = ?
              AND payload = ? AND consumed_at_utc IS NULL AND expires_at_utc > ?
            ORDER BY created_at_utc DESC
            LIMIT 1
            """,
            (chat_id, actor_user_id, action_type, payload, now_ts),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return PendingAction(
            token=row["token"],
            chat_id=row["chat_id"],
            actor_user_id=row["actor_user_id"],
            action_type=row["action_type"],
            target_id=row["target_id"],
            payload=row["payload"],
            expires_at_utc=row["expires_at_utc"],
            consumed_at_utc=row["consumed_at_utc"],
            created_at_utc=row["created_at_utc"],
        )

    async def consume_pending_action(
        self,
        conn: aiosqlite.Connection,
        *,
        token: str,
        chat_id: int,
        actor_user_id: int,
        now_ts: int,
    ) -> bool:
        """Atomically mark a non-expired, actor-owned pending action as consumed."""
        cursor = await conn.execute(
            """
            UPDATE pending_actions
            SET consumed_at_utc = ?
            WHERE token = ? AND chat_id = ? AND actor_user_id = ?
              AND consumed_at_utc IS NULL AND expires_at_utc > ?
            """,
            (now_ts, token, chat_id, actor_user_id, now_ts),
        )
        return cursor.rowcount == 1


def _verify_sqlite_integrity(path: Path, *, require_schema: bool = False) -> None:
    conn = sqlite3.connect(str(path), timeout=5.0)
    try:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        if not row or row[0] != "ok":
            raise ValueError(f"SQLite integrity check failed for {path}: {row}")
        if require_schema:
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if not tbl:
                raise ValueError(f"Backup file {path} is missing schema_migrations table.")
    finally:
        conn.close()


def backup_database(source_path: Path, dest_path: Path, *, overwrite: bool = False) -> Path:
    """Create a consistent backup of a live SQLite/WAL database using the SQLite Online Backup API."""
    src_resolved = source_path.resolve()
    dst_resolved = dest_path.resolve()
    if not src_resolved.is_file():
        raise FileNotFoundError(f"Source database does not exist: {src_resolved}")
    if src_resolved == dst_resolved:
        raise ValueError("Backup destination must differ from the source database path.")
    if dst_resolved.exists() and not overwrite:
        raise FileExistsError(
            f"Backup destination already exists: {dst_resolved}. Use --overwrite to replace."
        )

    dst_resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_resolved.with_suffix(dst_resolved.suffix + ".tmp")
    if tmp_path.exists():
        tmp_path.unlink()

    src_conn = sqlite3.connect(str(src_resolved), timeout=10.0)
    dst_conn = sqlite3.connect(str(tmp_path), timeout=10.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    except BaseException:
        dst_conn.close()
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    finally:
        src_conn.close()
    dst_conn.close()

    try:
        _verify_sqlite_integrity(tmp_path, require_schema=False)
    except BaseException:
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    tmp_path.replace(dst_resolved)
    return dst_resolved


def run_scheduled_backup(
    source_path: Path,
    backup_dir: Path,
    *,
    interval_hours: int = 24,
    retention_count: int = 7,
    now_utc: datetime | None = None,
) -> Path | None:
    """Create a rolling online SQLite backup if at least interval_hours elapsed since the last one.

    Returns the created backup path, or None if skipped (disabled or recent backup already exists).
    """
    if interval_hours <= 0:
        return None
    if not source_path.is_file():
        return None

    now = now_utc or datetime.now(UTC)
    now_ts = now.timestamp()
    backup_dir.mkdir(parents=True, exist_ok=True)

    existing = sorted(
        backup_dir.glob("assistant-*.sqlite3"),
        key=lambda p: p.name,
    )
    if existing:
        newest = existing[-1]
        age_seconds = now_ts - newest.stat().st_mtime
        if age_seconds < interval_hours * 3600:
            return None

    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    dest = backup_dir / f"assistant-{stamp}.sqlite3"
    created = backup_database(source_path, dest, overwrite=True)

    # Prune oldest snapshots beyond retention_count to keep persistent volume usage bounded.
    all_snapshots = sorted(backup_dir.glob("assistant-*.sqlite3"), key=lambda p: p.name)
    excess = len(all_snapshots) - retention_count
    if excess > 0:
        for old_file in all_snapshots[:excess]:
            with contextlib.suppress(OSError):
                old_file.unlink()

    return created


def restore_database(
    backup_path: Path,
    target_path: Path,
    *,
    confirmed: bool = False,
) -> Path | None:
    """Safely restore a validated backup into target_path.

    Requires explicit confirmation, verifies backup integrity, checks the target is not actively
    locked by a running bot, preserves an automatic pre-restore backup of any existing target,
    and removes stale WAL/SHM sidecar files.
    """
    if not confirmed:
        raise ValueError(
            "Restore refused without explicit confirmation (pass confirmed=True / --confirm-restore)."
        )

    bkp_resolved = backup_path.resolve()
    tgt_resolved = target_path.resolve()
    if not bkp_resolved.is_file():
        raise FileNotFoundError(f"Backup file not found: {bkp_resolved}")
    if bkp_resolved == tgt_resolved:
        raise ValueError("Backup path and target database path must be different.")

    _verify_sqlite_integrity(bkp_resolved, require_schema=True)

    pre_restore_backup: Path | None = None
    if tgt_resolved.exists():
        # Ensure no running bot holds a write lock on the target database.
        check_conn = sqlite3.connect(str(tgt_resolved), timeout=1.0)
        try:
            check_conn.execute("BEGIN EXCLUSIVE;")
            check_conn.execute("ROLLBACK;")
        except sqlite3.OperationalError as exc:
            raise RuntimeError(
                "Target database appears to be in use. Stop the running bot before restoring."
            ) from exc
        finally:
            check_conn.close()

        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        pre_restore_backup = tgt_resolved.with_name(
            f"{tgt_resolved.stem}.pre-restore-{stamp}{tgt_resolved.suffix}"
        )
        backup_database(tgt_resolved, pre_restore_backup, overwrite=False)

    tgt_resolved.parent.mkdir(parents=True, exist_ok=True)
    tmp_restore = tgt_resolved.with_suffix(tgt_resolved.suffix + ".restoring")
    if tmp_restore.exists():
        tmp_restore.unlink()

    src_conn = sqlite3.connect(str(bkp_resolved), timeout=5.0)
    dst_conn = sqlite3.connect(str(tmp_restore), timeout=5.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()

    _verify_sqlite_integrity(tmp_restore, require_schema=True)

    # Remove stale WAL/SHM files so SQLite does not replay old WAL pages onto the restored DB.
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(tgt_resolved) + suffix)
        if sidecar.exists():
            sidecar.unlink()

    tmp_restore.replace(tgt_resolved)
    return pre_restore_backup


def migrate_group_chat_id(
    database_path: Path,
    old_chat_id: int,
    new_chat_id: int,
    *,
    confirmed: bool = False,
) -> Path:
    """Explicit admin-operated migration when a Telegram group upgrades to a supergroup.

    Creates a backup first and updates all chat-scoped records in one atomic transaction.
    """
    if not confirmed:
        raise ValueError(
            "Group migration refused without explicit confirmation (--confirm-migrate)."
        )
    if old_chat_id >= 0 or new_chat_id >= 0:
        raise ValueError("Both old_chat_id and new_chat_id must be negative Telegram group IDs.")
    if old_chat_id == new_chat_id:
        raise ValueError("old_chat_id and new_chat_id must be different.")

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    safety_backup = database_path.resolve().with_name(
        f"{database_path.stem}.pre-migrate-{stamp}{database_path.suffix}"
    )
    backup_database(database_path, safety_backup, overwrite=False)

    conn = sqlite3.connect(str(database_path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute("PRAGMA defer_foreign_keys = ON;")
        for table in (
            "members",
            "tasks",
            "links",
            "reminders",
            "audit_events",
            "processed_updates",
            "pending_actions",
            "digest_state",
        ):
            conn.execute(
                f"UPDATE {table} SET chat_id = ? WHERE chat_id = ?", (new_chat_id, old_chat_id)
            )
        conn.execute("COMMIT;")
    except BaseException:
        conn.execute("ROLLBACK;")
        raise
    finally:
        conn.close()

    return safety_backup
