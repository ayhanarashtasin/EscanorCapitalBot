from __future__ import annotations

from pathlib import Path

import pytest
from telegram import Update

from company_assistant.app import (
    _post_init,
    _post_shutdown,
    _post_stop,
    build_application,
    build_discovery_application,
)
from company_assistant.commands import COMMAND_NAMES, MANDATORY_COMMAND_NAMES
from company_assistant.models import ReminderStatus, TaskStatus
from tests.conftest import (
    ALICE_ID,
    ALLOWED_CHAT_ID,
    BOB_ID,
    BOSS_ID,
    BOT_USERNAME,
    FAKE_TOKEN,
    OTHER_CHAT_ID,
    BotHarness,
    FakeClock,
    FakeTelegramRequest,
    make_settings,
)


async def test_startup_registers_all_commands_scoped_to_allowed_chat(harness: BotHarness) -> None:
    set_calls = harness.request.calls_for("setMyCommands")
    assert len(set_calls) == 1
    params = set_calls[0].params
    assert params["scope"] == {"type": "chat", "chat_id": ALLOWED_CHAT_ID}
    registered_names = {c["command"] for c in params["commands"]}
    assert MANDATORY_COMMAND_NAMES.issubset(registered_names)
    assert registered_names == COMMAND_NAMES
    assert "chatid" not in registered_names


async def test_startup_refuses_to_auto_delete_existing_webhook(
    tmp_path: Path, fake_clock: FakeClock
) -> None:
    settings = make_settings(tmp_path)
    req = FakeTelegramRequest()
    req.webhook_url = "https://other-host.example.com/webhook"
    app = build_application(
        settings,
        clock=fake_clock,
        request=req,
        get_updates_request=req,
        start_worker=False,
    )
    await app.initialize()
    try:
        with pytest.raises(RuntimeError, match="active webhook"):
            await _post_init(app)
        assert req.calls_for("deleteWebhook") == []
    finally:
        await _post_stop(app)
        await app.shutdown()
        await _post_shutdown(app)


async def test_end_to_end_command_workflows_html_escaping_and_threads(harness: BotHarness) -> None:
    # 1. /start, /help, /privacy in approved group
    await harness.send_command("/start", user_id=BOSS_ID)
    assert "Company Assistant is ready" in harness.request.last_message()["text"]

    await harness.send_command("/help", user_id=BOSS_ID)
    help_text = harness.request.last_message()["text"]
    for cmd in MANDATORY_COMMAND_NAMES:
        assert f"/{cmd}" in help_text

    await harness.send_command("/privacy", user_id=BOSS_ID)
    assert "Data &amp; Privacy Notice" in harness.request.last_message()["text"]

    # 2. /whoami & /members
    await harness.send_command(
        "/whoami", user_id=ALICE_ID, first_name="Alice <QA>", username="alice"
    )
    whoami_text = harness.request.last_message()["text"]
    assert str(ALICE_ID) in whoami_text
    assert "Alice &lt;QA&gt;" in whoami_text  # HTML escaped!

    await harness.send_command("/members", user_id=BOSS_ID)
    assert "Alice &lt;QA&gt;" in harness.request.last_message()["text"]

    # 3. /task direct + HTML escaping + topic thread preservation + duplicate update replay
    await harness.send_command(
        f"/task@{BOT_USERNAME} Complete <Grabbit> & landing page\nCheck mobile layout",
        user_id=BOSS_ID,
        thread_id=42,
        update_id=777,
    )
    msg1 = harness.request.last_message()
    assert "Task #1 created" in msg1["text"]
    assert "Complete &lt;Grabbit&gt; &amp; landing page" in msg1["text"]
    assert msg1["message_thread_id"] == 42

    # Replaying same update_id=777 does not create Task #2
    await harness.send_command(
        f"/task@{BOT_USERNAME} Complete <Grabbit> & landing page\nCheck mobile layout",
        user_id=BOSS_ID,
        thread_id=42,
        update_id=777,
    )
    assert "Task #1 already created" in harness.request.last_message()["text"]
    _, count = await harness.services.tasks_repo.list_tasks(ALLOWED_CHAT_ID, limit=10, offset=0)
    assert count == 1

    # 4. /task from replied-to message text, caption, and non-text error
    await harness.send_command(
        f"/task@{BOT_USERNAME}",
        user_id=BOSS_ID,
        reply_to={
            "message_id": 2001,
            "date": int(harness.clock().timestamp()),
            "chat": {"id": ALLOWED_CHAT_ID, "type": "supergroup"},
            "from": {"id": BOB_ID, "is_bot": False, "first_name": "Bob", "username": "bob"},
            "text": "Client asked for logo update",
        },
    )
    assert "Task #2 created" in harness.request.last_message()["text"]
    t2 = await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 2)
    assert t2 is not None and t2.source_message_id == 2001

    # Reply to photo with caption
    await harness.send_command(
        "/task",
        user_id=BOSS_ID,
        reply_to={
            "message_id": 2002,
            "date": int(harness.clock().timestamp()),
            "chat": {"id": ALLOWED_CHAT_ID, "type": "supergroup"},
            "from": {"id": BOB_ID, "is_bot": False, "first_name": "Bob"},
            "caption": "Fix banner typo from screenshot",
        },
    )
    assert "Task #3 created" in harness.request.last_message()["text"]

    # Direct text AND reply both present: uses explicit text while keeping source_message_id
    await harness.send_command(
        "/task Follow up on client quote",
        user_id=BOSS_ID,
        reply_to={
            "message_id": 2004,
            "date": int(harness.clock().timestamp()),
            "chat": {"id": ALLOWED_CHAT_ID, "type": "supergroup"},
            "from": {"id": BOB_ID, "is_bot": False, "first_name": "Bob"},
            "text": "Long original chat paragraph...",
        },
    )
    t4 = await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 4)
    assert (
        t4 is not None and t4.title == "Follow up on client quote" and t4.source_message_id == 2004
    )

    # Reply with neither text nor caption -> helpful error
    await harness.send_command(
        "/task",
        user_id=BOSS_ID,
        reply_to={
            "message_id": 2003,
            "date": int(harness.clock().timestamp()),
            "chat": {"id": ALLOWED_CHAT_ID, "type": "supergroup"},
            "from": {"id": BOB_ID, "is_bot": False, "first_name": "Bob"},
        },
    )
    assert "no text or caption" in harness.request.last_message()["text"].lower()

    # 5. /assign by @username, reply-to-message, and TEXT_MENTION; reject bot reply
    await harness.send_command("/assign 1 @alice", user_id=BOSS_ID)
    assert "assigned to" in harness.request.last_message()["text"]

    await harness.send_command(
        "/assign 2",
        user_id=BOSS_ID,
        reply_to={
            "message_id": 2010,
            "date": int(harness.clock().timestamp()),
            "chat": {"id": ALLOWED_CHAT_ID, "type": "supergroup"},
            "from": {"id": BOB_ID, "is_bot": False, "first_name": "Bob", "username": "bob"},
            "text": "I can take this",
        },
    )
    assert (await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 2)).assigned_to == BOB_ID

    # Assign via TEXT_MENTION entity (even when bot is non-admin and getChatMember returns 403)
    harness.request.member_lookup_forbidden = True
    await harness.send_command(
        "/assign 3 Charlie",
        user_id=BOSS_ID,
        entities=[
            {
                "type": "text_mention",
                "offset": 10,
                "length": 7,
                "user": {"id": 4004, "is_bot": False, "first_name": "Charlie"},
            }
        ],
    )
    assert (await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 3)).assigned_to == 4004
    harness.request.member_lookup_forbidden = False

    # Reject assigning via reply to a bot
    await harness.send_command(
        "/assign 3",
        user_id=BOSS_ID,
        reply_to={
            "message_id": 2011,
            "date": int(harness.clock().timestamp()),
            "chat": {"id": ALLOWED_CHAT_ID, "type": "supergroup"},
            "from": {"id": 999999, "is_bot": True, "first_name": "OtherBot"},
            "text": "Automated message",
        },
    )
    assert "cannot assign" in harness.request.last_message()["text"].lower()

    # /mytasks for Alice returns active task #1 in sequential link-style numbering
    await harness.send_command(
        "/mytasks", user_id=ALICE_ID, first_name="Alice <QA>", username="alice"
    )
    assert "<b>1.</b>" in harness.request.last_message()["text"]

    # 6. /deadline, /priority, /edit, /inprogress, /remind, /reminders, /cancelreminder, /done, /reopen
    await harness.send_command("/deadline 1 2026-12-20 18:00", user_id=BOSS_ID)
    assert "20 Dec 2026, 18:00 (Asia/Dhaka)" in harness.request.last_message()["text"]

    await harness.send_command("/priority 1 high", user_id=BOSS_ID)
    assert "High" in harness.request.last_message()["text"]

    await harness.send_command("/edit 1 Complete Grabbit landing page v2", user_id=BOSS_ID)
    assert "landing page v2" in harness.request.last_message()["text"]

    await harness.send_command(
        "/inprogress 1", user_id=ALICE_ID, first_name="Alice", username="alice"
    )
    assert (
        await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1)
    ).status == TaskStatus.IN_PROGRESS

    await harness.send_command(
        "/remind 1 in 30m", user_id=ALICE_ID, first_name="Alice", username="alice"
    )
    assert "Reminder #1 scheduled" in harness.request.last_message()["text"]

    await harness.send_command("/reminders", user_id=ALICE_ID, first_name="Alice", username="alice")
    assert "Reminder #1" in harness.request.last_message()["text"]

    await harness.send_command(
        "/cancelreminder 1", user_id=ALICE_ID, first_name="Alice", username="alice"
    )
    assert (
        await harness.services.reminders_repo.get_reminder(ALLOWED_CHAT_ID, 1)
    ).status == ReminderStatus.CANCELED

    await harness.send_command("/done 1", user_id=ALICE_ID, first_name="Alice", username="alice")
    assert (
        await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1)
    ).status == TaskStatus.DONE

    await harness.send_command("/pending", user_id=BOSS_ID)
    pending_text = harness.request.last_message()["text"]
    assert "landing page v2" not in pending_text
    assert "<b>1.</b> Client asked for logo update" in pending_text

    await harness.send_command("/reopen 1", user_id=BOSS_ID)
    assert (
        await harness.services.tasks_repo.get_task(ALLOWED_CHAT_ID, 1)
    ).status == TaskStatus.OPEN

    # 7. /link direct, reply with TEXT_LINK, duplicate, /links, /unlink, /search
    await harness.send_command("/link Grabbit Website https://grabbit.example.com", user_id=BOSS_ID)
    assert "Link #1 saved" in harness.request.last_message()["text"]

    await harness.send_command("/link Grabbit Website https://grabbit.example.com", user_id=BOSS_ID)
    assert "Already saved as Link #1" in harness.request.last_message()["text"]

    await harness.send_command(
        "/link Design Spec",
        user_id=BOSS_ID,
        reply_to={
            "message_id": 2020,
            "date": int(harness.clock().timestamp()),
            "chat": {"id": ALLOWED_CHAT_ID, "type": "supergroup"},
            "from": {"id": ALICE_ID, "is_bot": False, "first_name": "Alice"},
            "text": "Check the latest Figma here",
            "entities": [
                {
                    "type": "text_link",
                    "offset": 17,
                    "length": 5,
                    "url": "https://figma.example.com/grabbit-spec",
                }
            ],
        },
    )
    assert "Link #2 saved" in harness.request.last_message()["text"]

    await harness.send_command("/links", user_id=BOSS_ID)
    links_text = harness.request.last_message()["text"]
    assert "<b>1.</b>" in links_text and "Grabbit Website" in links_text
    assert "<b>2.</b>" in links_text and "Design Spec" in links_text

    await harness.send_command("/search Grabbit --page 1", user_id=BOSS_ID)
    search_text = harness.request.last_message()["text"]
    assert "Task #1" in search_text and "Link #1" in search_text

    # Unlink confirmation flow
    await harness.send_command("/unlink 2", user_id=BOSS_ID)
    unlink_cb = harness.request.last_message()["reply_markup"]["inline_keyboard"][0][0][
        "callback_data"
    ]
    await harness.press_button(unlink_cb, user_id=BOSS_ID)
    assert await harness.services.links_repo.get_link(ALLOWED_CHAT_ID, 2) is None


async def test_unauthorized_chats_receive_no_workspace_data(harness: BotHarness) -> None:
    await harness.send_command("/task Confidential company roadmap", user_id=BOSS_ID)

    # Other group -> completely ignored (no sendMessage)
    before = len(harness.request.calls_for("sendMessage"))
    await harness.send_command("/tasks", user_id=BOSS_ID, chat_id=OTHER_CHAT_ID)
    assert len(harness.request.calls_for("sendMessage")) == before

    # Private chat /start -> generic message with ZERO workspace data
    await harness.send_command("/start", user_id=BOSS_ID, chat_id=BOSS_ID, chat_type="private")
    dm_text = harness.request.last_message()["text"]
    assert "Confidential" not in dm_text
    assert str(ALLOWED_CHAT_ID) not in dm_text

    # Private chat /tasks -> silently ignored
    before_dm_tasks = len(harness.request.calls_for("sendMessage"))
    await harness.send_command("/tasks", user_id=BOSS_ID, chat_id=BOSS_ID, chat_type="private")
    assert len(harness.request.calls_for("sendMessage")) == before_dm_tasks


async def test_discovery_mode_prints_only_targeted_group_chatid(tmp_path: Path) -> None:
    req = FakeTelegramRequest()
    printed: list[str] = []
    app = build_discovery_application(
        FAKE_TOKEN,
        request=req,
        get_updates_request=req,
        output_fn=printed.append,
    )
    await app.initialize()
    try:
        # Run post_init directly to verify identity & webhook check
        await app.post_init(app)  # type: ignore[misc]
        assert req.calls_for("setMyCommands") == []
        assert req.calls_for("sendMessage") == []

        # Bare /chatid is ignored
        u_bare = Update.de_json(
            {
                "update_id": 1,
                "message": {
                    "message_id": 1,
                    "date": 1797328800,
                    "chat": {"id": -100333444, "type": "supergroup"},
                    "from": {"id": 1495582632, "is_bot": False, "first_name": "Owner"},
                    "text": "/chatid",
                    "entities": [{"type": "bot_command", "offset": 0, "length": 7}],
                },
            },
            app.bot,
        )
        await app.process_update(u_bare)

        # Private chat /chatid@bot is ignored
        u_priv = Update.de_json(
            {
                "update_id": 2,
                "message": {
                    "message_id": 2,
                    "date": 1797328800,
                    "chat": {"id": 1495582632, "type": "private"},
                    "from": {"id": 1495582632, "is_bot": False, "first_name": "Owner"},
                    "text": f"/chatid@{BOT_USERNAME}",
                    "entities": [
                        {"type": "bot_command", "offset": 0, "length": 8 + len(BOT_USERNAME)}
                    ],
                },
            },
            app.bot,
        )
        await app.process_update(u_priv)
        assert not any("Chat ID:" in ln for ln in printed)

        # Addressed /chatid@<bot_username> in a group prints ONLY Chat ID and User ID
        u_ok = Update.de_json(
            {
                "update_id": 3,
                "message": {
                    "message_id": 3,
                    "date": 1797328800,
                    "chat": {"id": -100333444, "type": "supergroup"},
                    "from": {
                        "id": 1495582632,
                        "is_bot": False,
                        "first_name": "Owner",
                        "username": "secretname",
                    },
                    "text": f"/chatid@{BOT_USERNAME}",
                    "entities": [
                        {"type": "bot_command", "offset": 0, "length": 8 + len(BOT_USERNAME)}
                    ],
                },
            },
            app.bot,
        )
        await app.process_update(u_ok)
        id_lines = [ln for ln in printed if ln.startswith("Chat ID:")]
        assert id_lines == ["Chat ID: -100333444 | User ID: 1495582632"]
        assert not any("secretname" in ln for ln in printed)
        assert req.calls_for("sendMessage") == []
    finally:
        await app.shutdown()


async def test_conflict_error_handler_stops_running_and_redacts_token(
    harness: BotHarness, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace

    from telegram.error import Conflict

    from company_assistant.app import _error_handler

    stopped = False

    def _stop_running() -> None:
        nonlocal stopped
        stopped = True

    fake_app = SimpleNamespace(bot_data=harness.app.bot_data, stop_running=_stop_running)
    fake_ctx = SimpleNamespace(
        application=fake_app,
        error=Conflict(f"Conflict on https://api.telegram.org/bot{FAKE_TOKEN}/getUpdates"),
    )
    with caplog.at_level("CRITICAL"):
        await _error_handler(None, fake_ctx)  # type: ignore[arg-type]

    assert stopped is True
    assert any("Conflict" in rec.message for rec in caplog.records)
    assert all(FAKE_TOKEN not in rec.message for rec in caplog.records)


async def test_todo_archive_sequential_addlink_removelink_and_code_entity(
    harness: BotHarness,
) -> None:
    # 1. /todo adds a task; /done removes it from active /tasks and moves it into /archive
    await harness.send_command("/todo Build referral page", user_id=BOSS_ID)
    assert "Task #1 created" in harness.request.last_message()["text"]

    await harness.send_command("/todo Write release notes", user_id=BOSS_ID)
    assert "Task #2 created" in harness.request.last_message()["text"]

    await harness.send_command("/done 1", user_id=BOSS_ID)
    assert "moved to /archive" in harness.request.last_message()["text"]

    # /tasks shows Write release notes shifted up as 1. (without # or buttons), NOT archived Build referral page
    await harness.send_command("/tasks", user_id=BOSS_ID)
    active_msg = harness.request.last_message()
    active_text = active_msg["text"]
    assert "<b>1.</b> Write release notes" in active_text
    assert "Build referral page" not in active_text
    assert "#1" not in active_text and "#2" not in active_text
    assert "reply_markup" not in active_msg or active_msg["reply_markup"] is None

    # /removetask rejects unauthorized non-creator/non-admin, then removes & shifts up
    await harness.send_command("/todo Second active task", user_id=BOSS_ID)
    assert "Task #2 created" in harness.request.last_message()["text"]
    await harness.send_command("/removetask 1", user_id=BOB_ID, first_name="Bob", username="bob")
    assert "only the creator" in harness.request.last_message()["text"].lower()
    await harness.send_command("/removetask 1", user_id=BOSS_ID)
    rm_text = harness.request.last_message()["text"]
    assert "Removed task #1" in rm_text and "Write release notes" in rm_text
    assert "shifted up (1 left)" in rm_text
    await harness.send_command("/tasks", user_id=BOSS_ID)
    shifted_text = harness.request.last_message()["text"]
    assert "<b>1.</b> Second active task" in shifted_text
    assert "Write release notes" not in shifted_text
    await harness.send_command("/todo Third task appends", user_id=BOSS_ID)
    assert "Task #2 created" in harness.request.last_message()["text"]

    # /archive shows completed Task 1 without # prefix or buttons, NOT active Task #2
    await harness.send_command("/archive", user_id=BOSS_ID)
    arch_msg = harness.request.last_message()
    arch_text = arch_msg["text"]
    assert "<b>1.</b>" in arch_text and "Build referral page" in arch_text
    assert "#1" not in arch_text and "Write release notes" not in arch_text
    assert "Completed " in arch_text and "/reopen" in arch_text
    assert "reply_markup" not in arch_msg or arch_msg["reply_markup"] is None

    # /cleartasks enforces per-task permissions, moves cleared tasks to /archive, and cancels reminders
    await harness.send_command("/cleartasks", user_id=BOB_ID, first_name="Bob", username="bob")
    assert (
        "creator, assignee, or a configured admin" in harness.request.last_message()["text"].lower()
    )

    await harness.send_command(
        "/todo Alice own task", user_id=ALICE_ID, first_name="Alice", username="alice"
    )
    await harness.send_command(
        "/cleartasks", user_id=ALICE_ID, first_name="Alice", username="alice"
    )
    alice_clear = harness.request.last_message()["text"]
    assert "Cleared 1 task → /archive" in alice_clear
    assert "Alice own task" in alice_clear and "2 tasks skipped" in alice_clear

    # Boss clears all remaining active tasks (including cancelling a pending task reminder)
    await harness.send_command("/remind 1 in 2h", user_id=BOSS_ID)
    await harness.send_command("/cleartasks", user_id=BOSS_ID)
    boss_clear = harness.request.last_message()["text"]
    assert "Cleared 2 tasks → /archive" in boss_clear
    assert "1 pending reminder canceled" in boss_clear
    assert (
        await harness.services.task_service.list_board(ALLOWED_CHAT_ID, pending_only=True)
    ).total == 0
    await harness.send_command("/archive", user_id=BOSS_ID)
    arch_after = harness.request.last_message()["text"]
    assert "Second active task" in arch_after and "Third task appends" in arch_after
    assert "Alice own task" in arch_after
    await harness.send_command("/cleartasks", user_id=BOSS_ID)
    assert "No active tasks to clear" in harness.request.last_message()["text"]

    # /task and /tasks display full title and full multi-line description without 65-char truncation
    long_title = (
        "make sure tasks are numbered similar to link. Add a /removetask command. "
        "Remove the rest of the buttons from tasks. No need so much noise"
    )
    await harness.send_command(
        "/task For your ArbitrageBot.\n"
        "• Rename the ArbitrageBot to FundingRateArbitrageBot.\n"
        "• It made almost 20$ so far. What is the size trade it opens on Escanor?",
        user_id=BOSS_ID,
    )
    task_card_text = harness.request.last_message()["text"]
    assert "Rename the ArbitrageBot to FundingRateArbitrageBot." in task_card_text
    assert "What is the size trade it opens on Escanor?" in task_card_text

    await harness.send_command(f"/task {long_title}", user_id=BOSS_ID)
    await harness.send_command("/tasks", user_id=BOSS_ID)
    full_list_text = harness.request.last_message()["text"]
    assert "Rename the ArbitrageBot to FundingRateArbitrageBot." in full_list_text
    assert "What is the size trade it opens on Escanor?" in full_list_text
    assert long_title in full_list_text
    assert "…" not in full_list_text

    # 2. /addlink appends to bottom in numbered sequence 1, 2, 3
    await harness.send_command("/addlink First https://first.example.com", user_id=BOSS_ID)
    assert "Link #1 saved" in harness.request.last_message()["text"]

    await harness.send_command("/addlink Second https://second.example.com", user_id=BOSS_ID)
    assert "Link #2 saved" in harness.request.last_message()["text"]

    await harness.send_command("/addlink Third https://third.example.com", user_id=BOSS_ID)
    assert "Link #3 saved" in harness.request.last_message()["text"]

    # Unauthorized non-creator / non-admin cannot /removelink
    await harness.send_command("/removelink 1", user_id=BOB_ID, first_name="Bob", username="bob")
    assert "only the creator" in harness.request.last_message()["text"].lower()

    # /removelink 1 removes First and shifts Second -> 1, Third -> 2
    await harness.send_command("/removelink 1", user_id=BOSS_ID)
    assert "Removed link #1" in harness.request.last_message()["text"]
    assert "shifted up (2 left)" in harness.request.last_message()["text"]

    await harness.send_command("/links", user_id=BOSS_ID)
    seq_text = harness.request.last_message()["text"]
    assert "<b>1.</b>" in seq_text and "Second" in seq_text
    assert "<b>2.</b>" in seq_text and "Third" in seq_text
    assert "First" not in seq_text
    assert seq_text.index("Second") < seq_text.index("Third")

    # Next /addlink appends at bottom as #3
    await harness.send_command("/addlink Fourth https://fourth.example.com", user_id=BOSS_ID)
    assert "Link #3 saved" in harness.request.last_message()["text"]

    # 3. Copy-pasted monospace (`code` entity at offset 0, NO bot_command entity) still works!
    await harness.send_command(
        f"/whoami@{BOT_USERNAME}",
        user_id=ALICE_ID,
        first_name="Alice",
        username="alice",
        entities=[{"type": "code", "offset": 0, "length": 8 + len(BOT_USERNAME)}],
        auto_command_entity=False,
    )
    assert str(ALICE_ID) in harness.request.last_message()["text"]

    # 4. Standalone quick reminders: /remindme & /remind with d/h/m compound durations + reply mode
    await harness.send_command("/remindme", user_id=ALICE_ID, first_name="Alice", username="alice")
    assert "Supported" in harness.request.last_message()["text"]

    tasks_before = (await harness.services.task_service.list_board(ALLOWED_CHAT_ID)).total
    await harness.send_command(
        "/remindme 1h30m Check London open",
        user_id=ALICE_ID,
        first_name="Alice",
        username="alice",
        thread_id=42,
    )
    r_msg1 = harness.request.last_message()
    assert "Check London open" in r_msg1["text"] and r_msg1["message_thread_id"] == 42

    await harness.send_command(
        "/remind 2d4h Quarterly rebalance",
        user_id=ALICE_ID,
        first_name="Alice",
        username="alice",
    )
    assert "Quarterly rebalance" in harness.request.last_message()["text"]

    # Reply-to-message with `/remindme 45m`
    await harness.send_command(
        "/remindme 45m",
        user_id=ALICE_ID,
        first_name="Alice",
        username="alice",
        reply_to={
            "message_id": 2099,
            "date": int(harness.clock().timestamp()),
            "chat": {"id": ALLOWED_CHAT_ID, "type": "supergroup"},
            "from": {"id": BOB_ID, "is_bot": False, "first_name": "Bob"},
            "text": "Push server patch",
        },
    )
    assert "Push server patch" in harness.request.last_message()["text"]

    # Standalone reminders do NOT create extra tasks in /tasks
    tasks_after = (await harness.services.task_service.list_board(ALLOWED_CHAT_ID)).total
    assert tasks_after == tasks_before

    # /reminders shows quick reminders cleanly
    await harness.send_command("/reminders", user_id=ALICE_ID, first_name="Alice", username="alice")
    rems_text = harness.request.last_message()["text"]
    assert "Check London open" in rems_text and "Quarterly rebalance" in rems_text
