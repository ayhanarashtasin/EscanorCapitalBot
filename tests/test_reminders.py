from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut

from company_assistant.app import create_services
from company_assistant.db import Database
from company_assistant.models import ReminderStatus
from company_assistant.services.reminders import MAX_REMINDER_ATTEMPTS, ReminderError
from company_assistant.time_utils import TimeParseError, parse_reminder_time, to_epoch
from tests.conftest import (
    ALICE_ID,
    ALLOWED_CHAT_ID,
    FAKE_TOKEN,
    FakeClock,
    make_actor,
    make_settings,
)


class FakeSender:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.failures: list[Exception] = []
        self._seq = 500

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode=None,
        message_thread_id=None,
        link_preview_options=None,
    ):
        if self.failures:
            exc = self.failures.pop(0)
            raise exc
        self._seq += 1
        self.sent.append(
            {
                "message_id": self._seq,
                "chat_id": chat_id,
                "text": text,
                "thread_id": message_thread_id,
                "preview_disabled": bool(link_preview_options and link_preview_options.is_disabled),
            }
        )
        return SimpleNamespace(message_id=self._seq)


def test_parse_reminder_time_relative_rollover_and_past_rejection() -> None:
    dhaka = ZoneInfo("Asia/Dhaka")
    # 2026-12-15 10:00 UTC == 16:00 Asia/Dhaka
    now_utc = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)

    # Relative (single, compound, bare without `in`, and `in` prefix)
    assert parse_reminder_time("in 30m", now_utc, dhaka, "Asia/Dhaka") == to_epoch(now_utc) + 1800
    assert parse_reminder_time("45m", now_utc, dhaka, "Asia/Dhaka") == to_epoch(now_utc) + 2700
    assert parse_reminder_time("in 2h", now_utc, dhaka, "Asia/Dhaka") == to_epoch(now_utc) + 7200
    assert parse_reminder_time("1d", now_utc, dhaka, "Asia/Dhaka") == to_epoch(now_utc) + 86400
    assert parse_reminder_time("1h30m", now_utc, dhaka, "Asia/Dhaka") == to_epoch(now_utc) + 5400
    assert (
        parse_reminder_time("2d4h", now_utc, dhaka, "Asia/Dhaka")
        == to_epoch(now_utc) + 2 * 86400 + 4 * 3600
    )
    with pytest.raises(TimeParseError, match="Duplicate"):
        parse_reminder_time("1h2h", now_utc, dhaka, "Asia/Dhaka")
    with pytest.raises(TimeParseError, match="1 minute"):
        parse_reminder_time("0m", now_utc, dhaka, "Asia/Dhaka")

    # Time-only later today (18:00 Dhaka -> 12:00 UTC same day)
    ts_today = parse_reminder_time("18:00", now_utc, dhaka, "Asia/Dhaka")
    assert datetime.fromtimestamp(ts_today, tz=UTC) == datetime(2026, 12, 15, 12, 0, tzinfo=UTC)

    # Time-only already passed today (15:00 Dhaka -> rolls to tomorrow 2026-12-16 09:00 UTC)
    ts_tomorrow = parse_reminder_time("15:00", now_utc, dhaka, "Asia/Dhaka")
    assert datetime.fromtimestamp(ts_tomorrow, tz=UTC) == datetime(2026, 12, 16, 9, 0, tzinfo=UTC)

    # Absolute future
    ts_abs = parse_reminder_time("2026-12-20 17:00", now_utc, dhaka, "Asia/Dhaka")
    assert datetime.fromtimestamp(ts_abs, tz=UTC) == datetime(2026, 12, 20, 11, 0, tzinfo=UTC)

    # Past absolute rejected
    with pytest.raises(TimeParseError, match="future"):
        parse_reminder_time("2026-12-15 15:00", now_utc, dhaka, "Asia/Dhaka")


async def test_reminder_delivery_restart_recovery_and_no_duplicates(
    tmp_path: Path, fake_clock: FakeClock
) -> None:
    settings = make_settings(tmp_path)
    db1 = Database(settings.database_path)
    await db1.connect()
    await db1.migrate()
    svc1 = create_services(settings, db=db1, clock=fake_clock)

    alice = make_actor(ALICE_ID, display_name="Alice", username="alice", thread_id=77)
    task, _ = await svc1.task_service.create_task(alice, "Submit invoice")
    rem, _, _ = await svc1.reminder_service.schedule_reminder(alice, task.id, "in 30m")

    sender = FakeSender()
    # Before due time -> nothing sent
    stats_before = await svc1.reminder_service.process_due_reminders(sender)
    assert stats_before.claimed == 0 and len(sender.sent) == 0

    # Simulate restart while offline past due time!
    await db1.close()
    fake_clock.advance(minutes=45)

    db2 = Database(settings.database_path)
    await db2.connect()
    await db2.migrate()
    svc2 = create_services(settings, db=db2, clock=fake_clock)

    stats_after = await svc2.reminder_service.process_due_reminders(sender)
    assert stats_after.sent == 1
    assert len(sender.sent) == 1
    assert f"Reminder #{rem.id}" in sender.sent[0]["text"]
    assert f"Task #{task.id}" in sender.sent[0]["text"]
    assert sender.sent[0]["thread_id"] == 77
    assert sender.sent[0]["preview_disabled"] is True

    # Repeated worker run sends NOTHING again
    stats_repeat = await svc2.reminder_service.process_due_reminders(sender)
    assert stats_repeat.claimed == 0 and len(sender.sent) == 1

    await db2.close()


async def test_reminder_lease_recovery_retry_after_backoff_permanent_fail_and_thread_fallback(
    services, fake_clock: FakeClock
) -> None:
    alice = make_actor(ALICE_ID, display_name="Alice", thread_id=88)
    task, _ = await services.task_service.create_task(alice, "Fix production alert")
    rem, _, _ = await services.reminder_service.schedule_reminder(alice, task.id, "in 5m")

    fake_clock.advance(minutes=6)
    sender = FakeSender()

    # 1. RetryAfter honors exact retry_after delay
    sender.failures.append(RetryAfter(timedelta(seconds=45)))
    s1 = await services.reminder_service.process_due_reminders(sender)
    assert s1.retried == 1
    r1 = await services.reminders_repo.get_reminder(ALLOWED_CHAT_ID, rem.id)
    assert r1 is not None and r1.status == ReminderStatus.PENDING and r1.attempts == 1
    assert r1.next_attempt_at_utc == to_epoch(fake_clock()) + 45

    # Not due yet after 30s
    fake_clock.advance(seconds=30)
    assert (await services.reminder_service.process_due_reminders(sender)).claimed == 0

    # Due after +20s -> TimedOut triggers exponential backoff
    fake_clock.advance(seconds=20)
    sender.failures.append(
        TimedOut(f"Timed out calling https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage")
    )
    s2 = await services.reminder_service.process_due_reminders(sender)
    assert s2.retried == 1
    r2 = await services.reminders_repo.get_reminder(ALLOWED_CHAT_ID, rem.id)
    assert r2 is not None and r2.attempts == 2
    assert FAKE_TOKEN not in (r2.last_error or "")

    # 2. Simulate crashed worker lease (SENDING with expired claim_expires_at_utc)
    fake_clock.advance(seconds=500)
    async with services.db.transaction() as conn:
        await conn.execute(
            "UPDATE reminders SET status = 'SENDING', claim_expires_at_utc = ? WHERE id = ?",
            (to_epoch(fake_clock()) - 10, rem.id),
        )

    # 3. Thread-not-found BadRequest falls back cleanly to main chat
    sender.failures.append(BadRequest("Bad Request: message thread not found"))
    s3 = await services.reminder_service.process_due_reminders(sender)
    assert s3.recovered == 1 and s3.sent == 1
    assert sender.sent[-1]["thread_id"] is None
    assert "Original topic no longer available" in sender.sent[-1]["text"]

    # 4. Permanent Forbidden marks FAILED immediately
    rem2, _, _ = await services.reminder_service.schedule_reminder(alice, task.id, "in 1m")
    fake_clock.advance(minutes=2)
    sender.failures.append(Forbidden("Forbidden: bot was kicked from the supergroup chat"))
    s4 = await services.reminder_service.process_due_reminders(sender)
    assert s4.failed == 1
    r_fail = await services.reminders_repo.get_reminder(ALLOWED_CHAT_ID, rem2.id)
    assert r_fail is not None and r_fail.status == ReminderStatus.FAILED

    # 5. Exceeding MAX_REMINDER_ATTEMPTS on transient failures marks FAILED
    rem3, _, _ = await services.reminder_service.schedule_reminder(alice, task.id, "in 1m")
    fake_clock.advance(minutes=2)
    async with services.db.transaction() as conn:
        await conn.execute(
            "UPDATE reminders SET attempts = ? WHERE id = ?",
            (MAX_REMINDER_ATTEMPTS - 1, rem3.id),
        )
    sender.failures.append(TimedOut("timeout"))
    s5 = await services.reminder_service.process_due_reminders(sender)
    assert s5.failed == 1
    r3 = await services.reminders_repo.get_reminder(ALLOWED_CHAT_ID, rem3.id)
    assert r3 is not None and r3.status == ReminderStatus.FAILED


async def test_reminder_rate_limit_and_per_task_cap(services, fake_clock: FakeClock) -> None:
    alice = make_actor(ALICE_ID, display_name="Alice")
    task, _ = await services.task_service.create_task(alice, "Cap test")

    # 5 creates within 1 minute succeed, 6th hits rate limit
    for i in range(5):
        await services.reminder_service.schedule_reminder(alice, task.id, f"in {i + 1}h")
    with pytest.raises(ReminderError, match="Rate limit"):
        await services.reminder_service.schedule_reminder(alice, task.id, "in 6h")

    # Advance 2 minutes and add 5 more -> hits 10/task cap on 11th
    fake_clock.advance(minutes=2)
    for i in range(5):
        await services.reminder_service.schedule_reminder(alice, task.id, f"in {i + 10}h")
    fake_clock.advance(minutes=2)
    with pytest.raises(ReminderError, match="maximum of 10"):
        await services.reminder_service.schedule_reminder(alice, task.id, "in 20h")


async def test_optional_daily_digest_with_fake_time(tmp_path: Path) -> None:
    # 02:30 UTC == 08:30 Asia/Dhaka (before 09:00 digest time)
    clock = FakeClock(datetime(2026, 12, 15, 2, 30, tzinfo=UTC))
    settings = make_settings(tmp_path, ENABLE_DAILY_DIGEST="true", DAILY_DIGEST_TIME="09:00")
    db = Database(settings.database_path)
    await db.connect()
    await db.migrate()
    svc = create_services(settings, db=db, clock=clock)

    alice = make_actor(ALICE_ID, display_name="Alice")
    t1, _ = await svc.task_service.create_task(alice, "Morning review")
    await svc.task_service.set_deadline(alice, t1.id, "2026-12-15 17:00")

    sender = FakeSender()
    # 08:30 local -> not due yet
    assert await svc.reminder_service.process_daily_digest_if_due(sender) is False

    # 09:05 local -> sends once
    clock.advance(minutes=35)
    assert await svc.reminder_service.process_daily_digest_if_due(sender) is True
    assert len(sender.sent) == 1
    assert "Daily Task Digest" in sender.sent[0]["text"]
    assert "Morning review" in sender.sent[0]["text"]

    # Same day repeat (or restart) does NOT resend
    assert await svc.reminder_service.process_daily_digest_if_due(sender) is False
    assert len(sender.sent) == 1

    # Next day at 09:05 local -> sends again
    clock.advance(hours=24)
    assert await svc.reminder_service.process_daily_digest_if_due(sender) is True
    assert len(sender.sent) == 2

    await db.close()


async def test_standalone_quick_reminder_delivery_and_001_to_002_migration(
    tmp_path: Path, fake_clock: FakeClock
) -> None:
    db_path = tmp_path / "upgrade.sqlite3"
    # Bootstrap with 001_initial only and seed an existing task + task reminder.
    mig_dir = tmp_path / "migs_001"
    mig_dir.mkdir()
    src_migs = Path("company_assistant/migrations")
    (mig_dir / "001_initial.sql").write_text(
        (src_migs / "001_initial.sql").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    db1 = Database(db_path)
    await db1.connect()
    assert await db1.migrate(mig_dir) == ["001_initial"]
    settings = make_settings(tmp_path, DATABASE_PATH=str(db_path))
    svc1 = create_services(settings, db=db1, clock=fake_clock)
    alice = make_actor(ALICE_ID, display_name="Alice", username="alice", thread_id=55)
    t, _ = await svc1.task_service.create_task(alice, "Existing task")
    due1 = to_epoch(fake_clock()) + 3600
    async with db1.transaction() as conn:
        cur = await conn.execute(
            """
            INSERT INTO reminders (
                chat_id, task_id, created_by, thread_id, due_at_utc,
                status, attempts, next_attempt_at_utc, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, 'PENDING', 0, ?, ?)
            """,
            (ALLOWED_CHAT_ID, t.id, ALICE_ID, 55, due1, due1, to_epoch(fake_clock())),
        )
        rem_task_id = int(cur.lastrowid)
    await db1.close()

    # Now apply full migrations (002_standalone_reminders).
    db2 = Database(db_path)
    await db2.connect()
    assert await db2.migrate() == ["002_standalone_reminders"]
    svc2 = create_services(settings, db=db2, clock=fake_clock)

    # Existing task reminder survived migration intact.
    kept = await svc2.reminders_repo.get_reminder(ALLOWED_CHAT_ID, rem_task_id)
    assert kept is not None and kept.task_id == t.id

    # Schedule standalone reminder without task_id using compound duration 1h30m.
    quick, created = await svc2.reminder_service.schedule_quick_reminder(
        alice, "1h30m", "Check BTC chart"
    )
    assert created is True
    assert quick.id > rem_task_id
    assert quick.task_id is None and quick.note == "Check BTC chart"

    # Does NOT pollute /tasks list (still only the 1 seeded task).
    board = await svc2.task_service.list_board(ALLOWED_CHAT_ID)
    assert board.total == 1

    # Delivers standalone notification at 1h30m after first task reminder at 1h.
    sender = FakeSender()
    fake_clock.advance(minutes=65)
    stats1 = await svc2.reminder_service.process_due_reminders(sender)
    assert stats1.sent == 1 and "Existing task" in sender.sent[0]["text"]

    fake_clock.advance(minutes=30)
    stats2 = await svc2.reminder_service.process_due_reminders(sender)
    assert stats2.sent == 1
    assert f"Reminder #{quick.id}" in sender.sent[1]["text"]
    assert "Check BTC chart" in sender.sent[1]["text"]
    assert sender.sent[1]["thread_id"] == 55
    await db2.close()
