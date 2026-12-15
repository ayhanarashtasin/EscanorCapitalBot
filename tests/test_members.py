from __future__ import annotations

import pytest

from company_assistant.services.tasks import NotFoundError, ValidationError
from tests.conftest import ALICE_ID, ALLOWED_CHAT_ID, BOB_ID, make_actor


async def test_member_username_change_does_not_break_mytasks(services) -> None:
    alice = make_actor(ALICE_ID, display_name="Alice", username="alice_old")
    bob = make_actor(BOB_ID, display_name="Bob", username="bob_v1")

    bob_member = await services.task_service.record_actor(bob)
    task, _ = await services.task_service.create_task(alice, "Prepare Q4 report")
    await services.task_service.assign_task(alice, task.id, bob_member)

    # Bob changes username later
    bob_renamed = make_actor(BOB_ID, display_name="Bob New", username="bob_v2")
    await services.task_service.record_actor(bob_renamed)

    # Numeric lookup in /mytasks still returns Bob's assigned task
    mine = await services.task_service.list_board(ALLOWED_CHAT_ID, assigned_to=BOB_ID)
    assert [t.id for t in mine.items] == [task.id]

    # New @username resolves, old @username no longer matches
    resolved = await services.task_service.resolve_member_by_token(ALLOWED_CHAT_ID, "@bob_v2")
    assert resolved.user_id == BOB_ID
    with pytest.raises(NotFoundError):
        await services.task_service.resolve_member_by_token(ALLOWED_CHAT_ID, "@bob_v1")


async def test_ambiguous_username_and_left_kicked_and_fallback(services) -> None:
    # Two distinct users historically recorded with same normalized username -> ambiguous
    await services.members_repo.upsert_member(
        chat_id=ALLOWED_CHAT_ID,
        user_id=501,
        username="alex",
        display_name="Alex One",
        now_ts=1000,
    )
    await services.members_repo.upsert_member(
        chat_id=ALLOWED_CHAT_ID,
        user_id=502,
        username="Alex",
        display_name="Alex Two",
        now_ts=2000,
    )

    with pytest.raises(ValidationError, match="multiple"):
        await services.task_service.resolve_member_by_token(ALLOWED_CHAT_ID, "@alex")

    # Numeric ID disambiguates cleanly
    m501 = await services.task_service.resolve_member_by_token(ALLOWED_CHAT_ID, "501")
    assert m501.user_id == 501

    # getChatMember returning 'left' rejects assignment and updates stored status
    async def verify_left(_chat_id: int, _user_id: int) -> str | None:
        return "left"

    with pytest.raises(ValidationError, match="no longer an active member"):
        await services.task_service.resolve_member_by_token(
            ALLOWED_CHAT_ID, "501", verify_member_fn=verify_left
        )
    updated_501 = await services.members_repo.get_member(ALLOWED_CHAT_ID, 501)
    assert updated_501 is not None and updated_501.membership_status == "left"

    # Non-admin fallback (verifier returns None) succeeds for observed active member 502,
    # while still rejecting previously marked 'left' member 501.
    async def verify_unavailable(_chat_id: int, _user_id: int) -> str | None:
        return None

    m502 = await services.task_service.resolve_member_by_token(
        ALLOWED_CHAT_ID, "502", verify_member_fn=verify_unavailable
    )
    assert m502.user_id == 502

    with pytest.raises(ValidationError, match="no longer an active member"):
        await services.task_service.resolve_member_by_token(
            ALLOWED_CHAT_ID, "501", verify_member_fn=verify_unavailable
        )

    # Unknown numeric user ID rejected
    with pytest.raises(NotFoundError):
        await services.task_service.resolve_member_by_token(ALLOWED_CHAT_ID, "999999")
