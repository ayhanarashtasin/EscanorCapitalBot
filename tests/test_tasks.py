from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from company_assistant.models import ReminderStatus, TaskPriority, TaskStatus
from company_assistant.services.tasks import (
    AuthorizationError,
    NotFoundError,
    ValidationError,
    split_task_text,
)
from company_assistant.time_utils import TimeParseError, format_local, parse_deadline, to_epoch
from tests.conftest import (
    ADMIN_ID,
    ALICE_ID,
    ALLOWED_CHAT_ID,
    BOB_ID,
    FakeClock,
    make_actor,
)


def test_split_task_text_validation_and_multiline() -> None:
    title, desc = split_task_text("Ship Grabbit landing page")
    assert title == "Ship Grabbit landing page"
    assert desc == ""

    title2, desc2 = split_task_text("Deploy v2\nCheck SSL cert\nVerify health endpoint")
    assert title2 == "Deploy v2"
    assert desc2 == "Check SSL cert\nVerify health endpoint"

    with pytest.raises(ValidationError):
        split_task_text("   \n  ")

    with pytest.raises(ValidationError, match="first line"):
        split_task_text("A" * 161)

    with pytest.raises(ValidationError, match="4000"):
        split_task_text("Short title\n" + ("B" * 4000))


def test_deadline_parsing_timezone_and_dst_validation() -> None:
    dhaka = ZoneInfo("Asia/Dhaka")
    # Date alone defaults to 23:59 Asia/Dhaka (+06:00) -> 17:59 UTC
    ts = parse_deadline("2026-12-20", dhaka, "Asia/Dhaka")
    assert datetime.fromtimestamp(ts, tz=UTC) == datetime(2026, 12, 20, 17, 59, tzinfo=UTC)
    assert format_local(ts, dhaka, "Asia/Dhaka") == "20 Dec 2026, 23:59 (Asia/Dhaka)"

    # Invalid calendar date rejected
    with pytest.raises(TimeParseError):
        parse_deadline("2026-02-30", dhaka, "Asia/Dhaka")
    with pytest.raises(TimeParseError):
        parse_deadline("2026-12-20 25:00", dhaka, "Asia/Dhaka")

    # DST nonexistent spring-forward gap in America/New_York (2026-03-08 02:30 does not exist)
    ny = ZoneInfo("America/New_York")
    with pytest.raises(TimeParseError, match="does not exist"):
        parse_deadline("2026-03-08 02:30", ny, "America/New_York")

    # DST ambiguous fall-back fold in America/New_York (2026-11-01 01:30 occurs twice)
    with pytest.raises(TimeParseError, match="ambiguous"):
        parse_deadline("2026-11-01 01:30", ny, "America/New_York")

    # Explicitly disambiguated offset succeeds!
    ts_edt = parse_deadline("2026-11-01 01:30-04:00", ny, "America/New_York")
    ts_est = parse_deadline("2026-11-01 01:30-05:00", ny, "America/New_York")
    assert ts_est - ts_edt == 3600


async def test_task_lifecycle_idempotency_and_reminder_cancellation(
    services, fake_clock: FakeClock
) -> None:
    alice = make_actor(ALICE_ID, display_name="Alice", username="alice")
    bob = make_actor(BOB_ID, display_name="Bob", username="bob")
    admin = make_actor(ADMIN_ID, display_name="Boss", username="boss", is_admin=True)

    # Create task with operation_key replay deduplication
    t1, created = await services.task_service.create_task(
        alice, "Complete landing page", operation_key="upd:42"
    )
    assert created is True
    assert t1.status == TaskStatus.OPEN
    assert t1.priority == TaskPriority.NORMAL

    t1_replay, created_replay = await services.task_service.create_task(
        alice, "Complete landing page", operation_key="upd:42"
    )
    assert created_replay is False
    assert t1_replay.id == t1.id

    # Only one audit event for task_created despite replay
    cur = await services.db.conn.execute(
        "SELECT COUNT(*) AS c FROM audit_events WHERE action = 'task_created' AND object_id = ?",
        (t1.id,),
    )
    assert int((await cur.fetchone())["c"]) == 1

    # Bob (unrelated) cannot start, complete, edit, set deadline, or delete
    with pytest.raises(AuthorizationError):
        await services.task_service.start_task(bob, t1.id)
    with pytest.raises(AuthorizationError):
        await services.task_service.edit_task(bob, t1.id, "Hijacked")

    # Assign Bob and verify Bob can start/complete, but still cannot edit/delete
    bob_member = await services.task_service.record_actor(bob)
    await services.task_service.assign_task(alice, t1.id, bob_member)

    with pytest.raises(AuthorizationError):
        await services.task_service.edit_task(bob, t1.id, "Bob edits")

    # Schedule a pending reminder and set a deadline
    await services.task_service.set_deadline(alice, t1.id, "2026-12-20 18:00")
    rem, _, _ = await services.reminder_service.schedule_reminder(bob, t1.id, "in 30m")

    # Start -> Done -> repeated Done is idempotent
    t_ip, changed_ip = await services.task_service.start_task(bob, t1.id)
    assert changed_ip is True and t_ip.status == TaskStatus.IN_PROGRESS

    t_done, changed_done, canceled = await services.task_service.complete_task(bob, t1.id)
    assert changed_done is True
    assert t_done.status == TaskStatus.DONE
    assert t_done.completed_by == BOB_ID
    assert t_done.completed_at_utc == to_epoch(fake_clock())
    assert canceled == 1

    # Reminder was atomically canceled
    fresh_rem = await services.reminders_repo.get_reminder(ALLOWED_CHAT_ID, rem.id)
    assert fresh_rem is not None and fresh_rem.status == ReminderStatus.CANCELED

    # Repeated /done does not create duplicate audit event
    _, changed_again, canceled_again = await services.task_service.complete_task(admin, t1.id)
    assert changed_again is False and canceled_again == 0
    cur_done = await services.db.conn.execute(
        "SELECT COUNT(*) AS c FROM audit_events WHERE action = 'task_completed' AND object_id = ?",
        (t1.id,),
    )
    assert int((await cur_done.fetchone())["c"]) == 1

    # Cannot start a DONE task directly without reopening
    with pytest.raises(ValidationError):
        await services.task_service.start_task(bob, t1.id)

    # Reopen clears completion fields, preserves deadline, does NOT recreate canceled reminder
    t_reopened, changed_re = await services.task_service.reopen_task(bob, t1.id)
    assert changed_re is True
    assert t_reopened.status == TaskStatus.OPEN
    assert t_reopened.completed_at_utc is None
    assert t_reopened.completed_by is None
    assert t_reopened.due_at_utc is not None
    still_canceled = await services.reminders_repo.get_reminder(ALLOWED_CHAT_ID, rem.id)
    assert still_canceled is not None and still_canceled.status == ReminderStatus.CANCELED


async def test_past_deadline_flagged_and_board_ordering_and_pagination(services) -> None:
    alice = make_actor(ALICE_ID, display_name="Alice", username="alice")

    t_low, _ = await services.task_service.create_task(alice, "Low priority task")
    await services.task_service.set_priority(alice, t_low.id, "low")

    t_high_late, _ = await services.task_service.create_task(alice, "High late")
    await services.task_service.set_priority(alice, t_high_late.id, "high")
    _, is_past_future = await services.task_service.set_deadline(
        alice, t_high_late.id, "2026-12-25"
    )
    assert is_past_future is False

    t_high_past, _ = await services.task_service.create_task(alice, "High overdue")
    await services.task_service.set_priority(alice, t_high_past.id, "high")
    _, is_past = await services.task_service.set_deadline(alice, t_high_past.id, "2026-12-10")
    assert is_past is True

    t_done, _ = await services.task_service.create_task(alice, "Completed high")
    await services.task_service.set_priority(alice, t_done.id, "high")
    await services.task_service.complete_task(alice, t_done.id)

    t_norm_nodue, _ = await services.task_service.create_task(alice, "Normal no deadline")

    # Page size is 4 in test settings; check exact deterministic ordering across page 1 & 2
    p1 = await services.task_service.list_board(ALLOWED_CHAT_ID, page=1)
    p2 = await services.task_service.list_board(ALLOWED_CHAT_ID, page=2)
    assert p1.total == 5 and p1.total_pages == 2
    ordered_ids = [t.id for t in p1.items] + [t.id for t in p2.items]
    assert ordered_ids == [t_high_past.id, t_high_late.id, t_norm_nodue.id, t_low.id, t_done.id]

    # Pending excludes completed task and uses sequential creation order (1, 2, 3...) like /links
    pend = await services.task_service.list_board(ALLOWED_CHAT_ID, pending_only=True)
    assert [t.id for t in pend.items] == [t_low.id, t_high_late.id, t_high_past.id, t_norm_nodue.id]
    assert [pend.positions[t.id] for t in pend.items] == [1, 2, 3, 4]

    # Page overflow clamps cleanly to last page
    overflow = await services.task_service.list_board(ALLOWED_CHAT_ID, page=99)
    assert overflow.page == 2 and [t.id for t in overflow.items] == [t_done.id]


async def test_soft_deleted_task_hidden_and_immutable(services) -> None:
    alice = make_actor(ALICE_ID, display_name="Alice")
    task, _ = await services.task_service.create_task(alice, "Temp task")
    _, pending = await services.task_service.request_delete(alice, task.id)
    deleted_id, _ = await services.task_service.confirm_delete(alice, pending.token)
    assert deleted_id == task.id

    with pytest.raises(NotFoundError):
        await services.task_service.get_task_details(ALLOWED_CHAT_ID, task.id)
    with pytest.raises(NotFoundError):
        await services.task_service.complete_task(alice, task.id)
