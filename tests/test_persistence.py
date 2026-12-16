from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from company_assistant.app import create_services
from company_assistant.db import (
    Database,
    backup_database,
    migrate_group_chat_id,
    restore_database,
    run_scheduled_backup,
)
from tests.conftest import ALICE_ID, ALLOWED_CHAT_ID, FakeClock, make_actor, make_settings


async def test_persistence_across_reopen_idempotent_migrations_and_concurrent_creates(
    tmp_path: Path, fake_clock: FakeClock
) -> None:
    settings = make_settings(tmp_path)
    db = Database(settings.database_path)
    await db.connect()
    applied1 = await db.migrate()
    assert applied1 == ["001_initial", "002_standalone_reminders"]

    # Repeated migrate is a safe no-op
    applied2 = await db.migrate()
    assert applied2 == []

    svc = create_services(settings, db=db, clock=fake_clock)
    alice = make_actor(ALICE_ID, display_name="Alice")

    # Concurrent creates serialize cleanly without duplicate IDs or transaction collision
    results = await asyncio.gather(
        *(svc.task_service.create_task(alice, f"Concurrent task {i}") for i in range(10))
    )
    ids = [t.id for t, created in results if created]
    assert len(ids) == 10 and len(set(ids)) == 10

    # Foreign key constraint enforced on reminders (cross-chat task reference rejected)
    with pytest.raises(sqlite3.IntegrityError):
        async with db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO reminders (
                    chat_id, task_id, created_by, due_at_utc, status,
                    attempts, next_attempt_at_utc, created_at_utc
                ) VALUES (?, ?, ?, ?, 'PENDING', 0, ?, ?)
                """,
                (-1009999999, ids[0], ALICE_ID, 9999999999, 9999999999, 1000),
            )

    # Transaction rollback leaves zero partial state
    with pytest.raises(RuntimeError, match="boom"):
        async with db.transaction() as conn:
            await conn.execute(
                """
                INSERT INTO links (
                    chat_id, title, url, url_key, search_text, created_by, created_at_utc
                ) VALUES (?, 'Temp', 'https://temp.example.com', 'https://temp.example.com', 'temp', ?, 1000)
                """,
                (ALLOWED_CHAT_ID, ALICE_ID),
            )
            raise RuntimeError("boom")

    links_after_rb, total_links = await svc.links_repo.list_links(
        ALLOWED_CHAT_ID, limit=10, offset=0
    )
    assert total_links == 0 and links_after_rb == []

    # Close and reopen connection: all 10 tasks survive
    await db.close()
    db_reopened = Database(settings.database_path)
    await db_reopened.connect()
    await db_reopened.migrate()
    svc2 = create_services(settings, db=db_reopened, clock=fake_clock)
    _, total_after = await svc2.tasks_repo.list_tasks(ALLOWED_CHAT_ID, limit=20, offset=0)
    assert total_after == 10
    await db_reopened.close()


async def test_online_backup_restore_and_group_migration(
    tmp_path: Path, fake_clock: FakeClock
) -> None:
    settings = make_settings(tmp_path)
    db = Database(settings.database_path)
    await db.connect()
    await db.migrate()
    svc = create_services(settings, db=db, clock=fake_clock)

    alice = make_actor(ALICE_ID, display_name="Alice", username="alice")
    t1, _ = await svc.task_service.create_task(alice, "Critical project task")
    await svc.link_service.save_link(alice, title="Repo", raw_url="https://example.com/repo")
    await svc.reminder_service.schedule_reminder(alice, t1.id, "in 2h")

    # Online backup succeeds WHILE the WAL database connection is still open!
    bkp_path = tmp_path / "backups" / "snapshot.sqlite3"
    created_bkp = backup_database(settings.database_path, bkp_path)
    assert created_bkp.is_file()

    # Overwriting existing backup without overwrite=True is refused
    with pytest.raises(FileExistsError):
        backup_database(settings.database_path, bkp_path, overwrite=False)

    # Mutate live DB after backup
    await svc.task_service.create_task(alice, "After-backup task")
    await db.close()

    # Restore without confirmed=True is refused
    with pytest.raises(ValueError, match="confirmation"):
        restore_database(bkp_path, settings.database_path, confirmed=False)

    # Restore with confirmed=True succeeds and preserves pre-restore backup
    pre_backup = restore_database(bkp_path, settings.database_path, confirmed=True)
    assert pre_backup is not None and pre_backup.is_file()

    # Verify restored DB has only the 1 pre-backup task
    db2 = Database(settings.database_path)
    await db2.connect()
    svc2 = create_services(settings, db=db2, clock=fake_clock)
    tasks, total = await svc2.tasks_repo.list_tasks(ALLOWED_CHAT_ID, limit=10, offset=0)
    assert total == 1 and tasks[0].title == "Critical project task"
    await db2.close()

    # Test explicit group -> supergroup chat_id migration
    new_chat_id = -100777666555
    with pytest.raises(ValueError, match="confirmation"):
        migrate_group_chat_id(settings.database_path, ALLOWED_CHAT_ID, new_chat_id, confirmed=False)

    mig_backup = migrate_group_chat_id(
        settings.database_path, ALLOWED_CHAT_ID, new_chat_id, confirmed=True
    )
    assert mig_backup.is_file()

    db3 = Database(settings.database_path)
    await db3.connect()
    svc3 = create_services(settings, db=db3, clock=fake_clock)
    migrated_tasks, m_total = await svc3.tasks_repo.list_tasks(new_chat_id, limit=10, offset=0)
    assert m_total == 1 and migrated_tasks[0].title == "Critical project task"
    _, old_total = await svc3.tasks_repo.list_tasks(ALLOWED_CHAT_ID, limit=10, offset=0)
    assert old_total == 0
    await db3.close()


def test_admin_cli_backup_restore_and_privacy_commands(
    tmp_path: Path, fake_clock: FakeClock, capsys: pytest.CaptureFixture[str]
) -> None:
    import json

    from company_assistant.__main__ import main

    db_path = tmp_path / "cli.sqlite3"
    env_file = tmp_path / ".env.test"
    env_file.write_text(f"DATABASE_PATH={db_path}\nBOT_TIMEZONE=Asia/Dhaka\n", encoding="utf-8")

    async def _seed() -> None:
        settings = make_settings(tmp_path, DATABASE_PATH=str(db_path))
        db = Database(db_path)
        await db.connect()
        await db.migrate()
        svc = create_services(settings, db=db, clock=fake_clock)
        alice = make_actor(ALICE_ID, display_name="Alice", username="alice")
        await svc.task_service.create_task(alice, "CLI verification task")
        await db.close()

    asyncio.run(_seed())

    # Backup CLI
    bkp = tmp_path / "cli-backup.sqlite3"
    assert main(["--env-file", str(env_file), "backup", "--out", str(bkp)]) == 0
    assert bkp.is_file()

    # Privacy export CLI
    export_file = tmp_path / "alice-export.json"
    assert (
        main(
            [
                "--env-file",
                str(env_file),
                "privacy",
                "export",
                "--chat-id",
                str(ALLOWED_CHAT_ID),
                "--user-id",
                str(ALICE_ID),
                "--out",
                str(export_file),
            ]
        )
        == 0
    )
    payload = json.loads(export_file.read_text(encoding="utf-8"))
    assert payload["member_profile"]["user_id"] == ALICE_ID
    assert len(payload["tasks"]) == 1

    # Privacy erase refused without --confirm-erase
    assert (
        main(
            [
                "--env-file",
                str(env_file),
                "privacy",
                "erase",
                "--chat-id",
                str(ALLOWED_CHAT_ID),
                "--user-id",
                str(ALICE_ID),
            ]
        )
        == 2
    )

    # Privacy erase succeeds with --confirm-erase
    assert (
        main(
            [
                "--env-file",
                str(env_file),
                "privacy",
                "erase",
                "--chat-id",
                str(ALLOWED_CHAT_ID),
                "--user-id",
                str(ALICE_ID),
                "--confirm-erase",
            ]
        )
        == 0
    )

    # Restore CLI restores pre-erasure snapshot
    assert (
        main(["--env-file", str(env_file), "restore", "--from", str(bkp), "--confirm-restore"]) == 0
    )
    # Privacy purge CLI runs cleanly
    assert main(["--env-file", str(env_file), "privacy", "purge"]) == 0
    capsys.readouterr()


async def test_scheduled_rolling_backups_and_retention(
    tmp_path: Path, fake_clock: FakeClock
) -> None:
    import os

    settings = make_settings(tmp_path)
    db = Database(settings.database_path)
    await db.connect()
    await db.migrate()
    svc = create_services(settings, db=db, clock=fake_clock)
    alice = make_actor(ALICE_ID, display_name="Alice")
    await svc.task_service.create_task(alice, "Survive redeploy")

    backup_dir = tmp_path / "vol_backups"

    # Disabled when interval_hours=0
    assert (
        run_scheduled_backup(
            settings.database_path,
            backup_dir,
            interval_hours=0,
            retention_count=2,
            now_utc=fake_clock(),
        )
        is None
    )

    # First run creates snapshot while WAL DB is open
    b1 = run_scheduled_backup(
        settings.database_path,
        backup_dir,
        interval_hours=24,
        retention_count=2,
        now_utc=fake_clock(),
    )
    assert b1 is not None and b1.is_file()
    os.utime(b1, (fake_clock().timestamp(), fake_clock().timestamp()))

    # Re-running within interval is a no-op (prevents backup spam on restarts)
    fake_clock.advance(hours=12)
    assert (
        run_scheduled_backup(
            settings.database_path,
            backup_dir,
            interval_hours=24,
            retention_count=2,
            now_utc=fake_clock(),
        )
        is None
    )

    # Create 2 more snapshots spaced 25h apart -> retention_count=2 prunes oldest (b1)
    fake_clock.advance(hours=13)
    b2 = run_scheduled_backup(
        settings.database_path,
        backup_dir,
        interval_hours=24,
        retention_count=2,
        now_utc=fake_clock(),
    )
    assert b2 is not None
    os.utime(b2, (fake_clock().timestamp(), fake_clock().timestamp()))

    fake_clock.advance(hours=25)
    b3 = run_scheduled_backup(
        settings.database_path,
        backup_dir,
        interval_hours=24,
        retention_count=2,
        now_utc=fake_clock(),
    )
    assert b3 is not None
    remaining = sorted(backup_dir.glob("assistant-*.sqlite3"))
    assert [p.name for p in remaining] == [b2.name, b3.name]
    assert not b1.exists()

    await db.close()
