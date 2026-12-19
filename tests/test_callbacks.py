from __future__ import annotations

import pytest

from company_assistant.models import TaskPriority, TaskStatus
from company_assistant.ui import cb_data
from tests.conftest import (
    ALICE_ID,
    ALLOWED_CHAT_ID,
    BOB_ID,
    BOSS_ID,
    BOT_USER_ID,
    BOT_USERNAME,
    OTHER_CHAT_ID,
    BotHarness,
)


def test_callback_data_length_guard() -> None:
    assert cb_data("t:v:1") == "t:v:1"
    with pytest.raises(ValueError):
        cb_data("")
    with pytest.raises(ValueError):
        cb_data("x" * 65)


async def test_inline_buttons_lifecycle_and_forged_callbacks(harness: BotHarness) -> None:
    # Alice registers and creates a task; Bob also registers
    await harness.send_command("/whoami", user_id=ALICE_ID, first_name="Alice", username="alice")
    await harness.send_command("/whoami", user_id=BOB_ID, first_name="Bob", username="bob")
    await harness.send_command(
        "/task Review API contract", user_id=ALICE_ID, first_name="Alice", username="alice"
    )

    # Verify card has real inline buttons
    card_msg = harness.request.last_message()
    markup = card_msg["reply_markup"]["inline_keyboard"]
    all_cb = [btn["callback_data"] for row in markup for btn in row if "callback_data" in btn]
    assert "t:s:1" in all_cb
    assert "t:d:1" in all_cb
    assert "t:a:1:1" in all_cb
    assert "t:dl:1" in all_cb
    assert "t:v:1" in all_cb

    # Bob (unrelated) taps Start -> rejected and answered promptly, task unchanged
    await harness.press_button("t:s:1", user_id=BOB_ID, first_name="Bob", username="bob")
    ans = harness.request.last_callback_answer()
    assert ans["show_alert"] is True
    t = await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1)
    assert t is not None and t.status == TaskStatus.OPEN

    # Alice opens Assign picker and picks Bob
    await harness.press_button("t:a:1:1", user_id=ALICE_ID, first_name="Alice", username="alice")
    await harness.press_button(
        f"t:as:1:{BOB_ID}", user_id=ALICE_ID, first_name="Alice", username="alice"
    )
    t = await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1)
    assert t is not None and t.assigned_to == BOB_ID

    # Now Bob (assignee) can Start and Complete via inline buttons
    await harness.press_button("t:s:1", user_id=BOB_ID, first_name="Bob", username="bob")
    assert (
        await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1)
    ).status == TaskStatus.IN_PROGRESS

    await harness.press_button("t:d:1", user_id=BOB_ID, first_name="Bob", username="bob")
    assert (
        await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1)
    ).status == TaskStatus.DONE

    # Reopen button
    await harness.press_button("t:r:1", user_id=BOB_ID, first_name="Bob", username="bob")
    assert (
        await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1)
    ).status == TaskStatus.OPEN

    # Details button fetches current DB state and shows priority/delete buttons
    await harness.press_button("t:v:1", user_id=ALICE_ID, first_name="Alice", username="alice")
    edit = harness.request.last_edit()
    assert "Review API contract" in edit["text"]
    await harness.press_button("t:p:1:H", user_id=ALICE_ID, first_name="Alice", username="alice")
    assert (
        await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1)
    ).priority == TaskPriority.HIGH

    # Set deadline button -> targeted expiring reply prompt -> reply sets deadline!
    await harness.press_button("t:dl:1", user_id=ALICE_ID, first_name="Alice", username="alice")
    prompt_call = harness.request.last_message()
    assert "/deadline 1 YYYY-MM-DD" in prompt_call["text"]
    # Find the message_id of the prompt message sent by FakeTelegramRequest
    prompt_msg_id = harness.request._msg_seq
    await harness.send_command(
        "2026-12-22 15:30",
        user_id=ALICE_ID,
        first_name="Alice",
        username="alice",
        reply_to={
            "message_id": prompt_msg_id,
            "date": int(harness.clock().timestamp()),
            "chat": {"id": ALLOWED_CHAT_ID, "type": "supergroup"},
            "from": {
                "id": BOT_USER_ID,
                "is_bot": True,
                "first_name": "Bot",
                "username": BOT_USERNAME,
            },
            "text": prompt_call["text"],
        },
    )
    t_due = await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1)
    assert t_due is not None and t_due.due_at_utc is not None

    # Forged / oversized / wrong-chat / stale callbacks fail harmlessly and are always answered
    for bad_data in ("t:d:999999", "t:d:abc", "evil:payload", "x" * 70, "noop"):
        before_answers = len(harness.request.calls_for("answerCallbackQuery"))
        await harness.press_button(bad_data, user_id=ALICE_ID, first_name="Alice", username="alice")
        assert len(harness.request.calls_for("answerCallbackQuery")) == before_answers + 1

    before_wrong = len(harness.request.calls_for("answerCallbackQuery"))
    await harness.press_button("t:d:1", user_id=BOSS_ID, chat_id=OTHER_CHAT_ID)
    assert len(harness.request.calls_for("answerCallbackQuery")) == before_wrong + 1
    assert harness.request.last_callback_answer()["text"] == "Not authorized."


async def test_confirmation_actor_binding_expiry_and_no_replay(harness: BotHarness) -> None:
    await harness.send_command(
        "/task Delete me safely", user_id=ALICE_ID, first_name="Alice", username="alice"
    )
    await harness.send_command("/delete 1", user_id=ALICE_ID, first_name="Alice", username="alice")

    confirm_kb = harness.request.last_message()["reply_markup"]["inline_keyboard"]
    confirm_cb = confirm_kb[0][0]["callback_data"]
    assert confirm_cb.startswith("cf:y:")

    # Another user (even admin!) tapping Alice's confirmation token is rejected
    await harness.press_button(confirm_cb, user_id=BOSS_ID, first_name="Boss", username="boss")
    assert harness.request.last_callback_answer()["show_alert"] is True
    assert await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1) is not None

    # Expiry check: advance past 5-minute TTL
    harness.clock.advance(minutes=6)
    await harness.press_button(confirm_cb, user_id=ALICE_ID, first_name="Alice", username="alice")
    assert "expired" in harness.request.last_callback_answer()["text"].lower()
    assert await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1) is not None

    # Request fresh confirmation, confirm once -> succeeds; replay -> rejected
    await harness.send_command("/delete 1", user_id=ALICE_ID, first_name="Alice", username="alice")
    fresh_cb = harness.request.last_message()["reply_markup"]["inline_keyboard"][0][0][
        "callback_data"
    ]

    await harness.press_button(fresh_cb, user_id=ALICE_ID, first_name="Alice", username="alice")
    assert await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1) is None

    # Replay attempt fails cleanly
    await harness.press_button(fresh_cb, user_id=ALICE_ID, first_name="Alice", username="alice")
    assert "already been processed" in harness.request.last_callback_answer()["text"].lower()


async def test_confirmation_rechecks_authorization_at_confirmation_time(
    tmp_path, fake_clock
) -> None:
    from company_assistant.app import create_services
    from company_assistant.db import Database
    from company_assistant.services.tasks import AuthorizationError
    from tests.conftest import make_actor, make_settings

    # Initially BOSS_ID (1001) is admin and requests deletion of Alice's task
    settings_with_admin = make_settings(tmp_path, ADMIN_USER_IDS="1001")
    db = Database(settings_with_admin.database_path)
    await db.connect()
    await db.migrate()
    svc1 = create_services(settings_with_admin, db=db, clock=fake_clock)
    alice = make_actor(ALICE_ID, display_name="Alice")
    boss = make_actor(BOSS_ID, display_name="Boss", is_admin=True)
    task, _ = await svc1.task_service.create_task(alice, "Protected task")
    _, pending = await svc1.task_service.request_delete(boss, task.id)

    # Admin privileges revoked before confirmation -> confirmation must be rejected
    settings_revoked = make_settings(tmp_path, ADMIN_USER_IDS="9999")
    svc2 = create_services(settings_revoked, db=db, clock=fake_clock)
    boss_revoked = make_actor(BOSS_ID, display_name="Boss", is_admin=False)
    with pytest.raises(AuthorizationError, match="no longer authorized"):
        await svc2.task_service.confirm_delete(boss_revoked, pending.token)
    assert await svc2.tasks_repo.get_task(ALLOWED_CHAT_ID, task.id) is not None
    await db.close()


async def test_personal_list_and_search_pagination_bound_to_actor(harness: BotHarness) -> None:
    await harness.send_command("/whoami", user_id=ALICE_ID, first_name="Alice", username="alice")
    await harness.send_command("/whoami", user_id=BOB_ID, first_name="Bob", username="bob")

    # Create 6 tasks assigned to Alice (page_size=4 -> 2 pages)
    for i in range(1, 7):
        await harness.send_command(
            f"/task Grabbit milestone {i}", user_id=ALICE_ID, first_name="Alice", username="alice"
        )
        await harness.send_command(
            f"/assign {i} @alice", user_id=ALICE_ID, first_name="Alice", username="alice"
        )

    # Alice opens /mytasks -> gets Next button bound to ALICE_ID
    await harness.send_command("/mytasks", user_id=ALICE_ID, first_name="Alice", username="alice")
    rows = harness.request.last_message()["reply_markup"]["inline_keyboard"]
    next_cb = [b["callback_data"] for r in rows for b in r if b["text"] == "Next →"][0]
    assert next_cb == f"pg:mytasks:2:{ALICE_ID}"

    # Bob tapping Alice's /mytasks pagination is blocked (never sees Alice's personal list as his own)
    await harness.press_button(next_cb, user_id=BOB_ID, first_name="Bob", username="bob")
    assert harness.request.last_callback_answer()["show_alert"] is True

    # Alice tapping her own pagination succeeds
    await harness.press_button(next_cb, user_id=ALICE_ID, first_name="Alice", username="alice")
    assert "Page 2/2" in harness.request.last_edit()["text"]

    # Same actor binding for /search pagination
    await harness.send_command(
        "/search Grabbit", user_id=ALICE_ID, first_name="Alice", username="alice"
    )
    s_rows = harness.request.last_message()["reply_markup"]["inline_keyboard"]
    s_next = [b["callback_data"] for r in s_rows for b in r if b["text"] == "Next →"][0]
    assert s_next.startswith("sp:")

    await harness.press_button(s_next, user_id=BOB_ID, first_name="Bob", username="bob")
    assert harness.request.last_callback_answer()["show_alert"] is True

    await harness.press_button(s_next, user_id=ALICE_ID, first_name="Alice", username="alice")
    assert "Page 2/2" in harness.request.last_edit()["text"]


async def test_native_ui_styles_copy_buttons_and_expandable_blocks(harness: BotHarness) -> None:
    # /whoami includes a CopyTextButton for the user's numeric ID
    await harness.send_command("/whoami", user_id=ALICE_ID, first_name="Alice", username="alice")
    whoami_msg = harness.request.last_message()
    copy_btn = whoami_msg["reply_markup"]["inline_keyboard"][0][0]
    assert copy_btn["text"] == "Copy user ID"
    assert copy_btn["copy_text"] == {"text": str(ALICE_ID)}

    # /help and /privacy use expandable blockquotes
    await harness.send_command("/help", user_id=ALICE_ID)
    assert "<blockquote expandable>" in harness.request.last_message()["text"]
    await harness.send_command("/privacy", user_id=ALICE_ID)
    assert "<blockquote expandable>" in harness.request.last_message()["text"]

    # Task with long description -> collapsed preview on creation, expandable quote on Details
    long_desc = "Detailed rollout checklist item " * 12
    await harness.send_command(f"/task Launch UI refresh\n{long_desc}", user_id=ALICE_ID)
    card_msg = harness.request.last_message()
    kb = card_msg["reply_markup"]["inline_keyboard"]
    styles_row0 = [btn.get("style") for btn in kb[0]]
    assert styles_row0 == ["primary", "success"]

    await harness.press_button("t:v:1", user_id=ALICE_ID)
    detail_edit = harness.request.last_edit()
    assert "<blockquote expandable>" in detail_edit["text"]
    detail_kb = detail_edit["reply_markup"]["inline_keyboard"]
    assert detail_kb[-1] == [{"text": "Delete task", "callback_data": "t:del:1", "style": "danger"}]

    # /delete confirmation puts danger Delete task above neutral Cancel
    await harness.send_command("/delete 1", user_id=ALICE_ID)
    del_kb = harness.request.last_message()["reply_markup"]["inline_keyboard"]
    assert del_kb[0][0]["style"] == "danger"
    assert del_kb[1][0]["text"] == "Cancel"
    assert "style" not in del_kb[1][0]

    # /addlink renders clean saved message without Open, Copy URL, or Remove link buttons
    await harness.send_command("/addlink Portal https://portal.example.com", user_id=ALICE_ID)
    addlink_msg = harness.request.last_message()
    assert "reply_markup" not in addlink_msg or addlink_msg["reply_markup"] is None

    # /links renders ALL links in one message with short numbering and no Page/Next controls
    for i in range(2, 7):
        await harness.send_command(
            f"/addlink Site {i} https://site{i}.example.com", user_id=ALICE_ID
        )
    await harness.send_command("/links", user_id=ALICE_ID)
    links_msg = harness.request.last_message()
    assert "6 saved" in links_msg["text"]
    assert "Page " not in links_msg["text"]
    for i in range(1, 7):
        assert f"<b>{i}.</b>" in links_msg["text"]
    assert "reply_markup" not in links_msg or links_msg["reply_markup"] is None

    # Stale pg:links callback from older chat history refreshes cleanly without pagination buttons
    await harness.press_button(f"pg:links:2:{ALICE_ID}", user_id=ALICE_ID)
    stale_edit = harness.request.last_edit()
    assert "6 saved" in stale_edit["text"] and "Page " not in stale_edit["text"]
    assert "reply_markup" not in stale_edit or stale_edit["reply_markup"] is None

    # /archive single page renders without # numbering and without task buttons
    await harness.send_command(
        "/task Archive sample", user_id=ALICE_ID, first_name="Alice", username="alice"
    )
    await harness.send_command("/done 2", user_id=ALICE_ID, first_name="Alice", username="alice")
    await harness.send_command("/archive", user_id=ALICE_ID, first_name="Alice", username="alice")
    arch_msg = harness.request.last_message()
    assert "<b>2.</b> Archive sample" in arch_msg["text"]
    assert "#2" not in arch_msg["text"]
    assert "by Alice" in arch_msg["text"] and "@alice" not in arch_msg["text"]
    assert "reply_markup" not in arch_msg or arch_msg["reply_markup"] is None
