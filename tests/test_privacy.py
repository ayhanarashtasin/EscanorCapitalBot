from __future__ import annotations

import pytest

from company_assistant.models import ReminderStatus
from company_assistant.services.privacy import build_privacy_summary
from tests.conftest import ALICE_ID, ALLOWED_CHAT_ID, BOB_ID, FakeClock, make_actor


async def test_privacy_summary_export_erasure_and_retention_purge(
    services, fake_clock: FakeClock
) -> None:
    summary = build_privacy_summary(services.settings)
    assert "PRIVACY.md" in summary
    assert "No AI" in summary

    alice = make_actor(ALICE_ID, display_name="Alice", username="alice")
    bob = make_actor(BOB_ID, display_name="Bob", username="bob")
    alice_member = await services.task_service.record_actor(alice)
    await services.task_service.record_actor(bob)

    t1, _ = await services.task_service.create_task(
        alice, "Alice authored task", operation_key="upd:101"
    )
    t2, _ = await services.task_service.create_task(bob, "Bob task assigned to Alice")
    await services.task_service.assign_task(bob, t2.id, alice_member)
    await services.link_service.save_link(
        alice, title="Alice Spec", raw_url="https://example.com/alice-spec"
    )
    rem, _, _ = await services.reminder_service.schedule_reminder(alice, t1.id, "in 2h")

    # Export scoped to Alice in ALLOWED_CHAT_ID
    exported = await services.privacy_service.export_user_data(ALLOWED_CHAT_ID, ALICE_ID)
    assert exported["member_profile"]["user_id"] == ALICE_ID
    assert {t["id"] for t in exported["tasks"]} == {t1.id, t2.id}
    assert len(exported["links"]) == 1
    assert len(exported["reminders"]) == 1
    assert len(exported["audit_events"]) >= 2

    # Erasure requires explicit confirmation
    with pytest.raises(ValueError, match="confirmation"):
        await services.privacy_service.erase_user_data(ALLOWED_CHAT_ID, ALICE_ID, confirmed=False)

    # Confirmed erasure removes member record, unassigns tasks, cancels Alice's pending reminders,
    # clears actor references, and optionally redacts authored content.
    stats = await services.privacy_service.erase_user_data(
        ALLOWED_CHAT_ID, ALICE_ID, confirmed=True, redact_authored=True
    )
    assert stats.members_deleted == 1
    assert stats.tasks_unassigned == 1
    assert stats.tasks_creator_cleared == 1
    assert stats.tasks_redacted == 1
    assert stats.links_redacted == 1
    assert stats.reminders_canceled == 1
    assert stats.audit_actor_cleared >= 2

    assert await services.members_repo.get_member(ALLOWED_CHAT_ID, ALICE_ID) is None
    fresh_t1 = await services.tasks_repo.get_task(ALLOWED_CHAT_ID, t1.id)
    assert fresh_t1 is not None and fresh_t1.created_by is None and fresh_t1.title == "[Redacted]"
    fresh_t2 = await services.tasks_repo.get_task(ALLOWED_CHAT_ID, t2.id)
    assert (
        fresh_t2 is not None
        and fresh_t2.assigned_to is None
        and fresh_t2.title == "Bob task assigned to Alice"
    )
    fresh_rem = await services.reminders_repo.get_reminder(ALLOWED_CHAT_ID, rem.id)
    assert (
        fresh_rem is not None
        and fresh_rem.status == ReminderStatus.CANCELED
        and fresh_rem.created_by is None
    )

    # Soft-delete retention purge removes items older than 30 days and prunes old processed_updates
    t_old_del, _ = await services.task_service.create_task(bob, "Will be purged")
    _, del_tok = await services.task_service.request_delete(bob, t_old_del.id)
    await services.task_service.confirm_delete(bob, del_tok.token)

    # Before 30 days -> not purged yet
    fake_clock.advance(days=10)
    early_purge = await services.privacy_service.purge_expired()
    assert early_purge.purged_tasks == 0
    assert early_purge.pruned_updates >= 1  # processed_updates retention is 7 days

    # After 31 total days -> soft-deleted task and redacted link permanently purged
    fake_clock.advance(days=21)
    late_purge = await services.privacy_service.purge_expired()
    assert late_purge.purged_tasks == 1
    assert late_purge.purged_links == 1
    assert (
        await services.tasks_repo.get_task(ALLOWED_CHAT_ID, t_old_del.id, include_deleted=True)
        is None
    )
