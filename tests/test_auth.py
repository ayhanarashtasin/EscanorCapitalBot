from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from telegram import CallbackQuery, Chat, Message, Update, User

from company_assistant.auth import (
    RateLimiter,
    authorize_update,
    can_cancel_reminder,
    can_change_task_status,
    can_create_reminder,
    can_delete_link,
    can_manage_task,
)
from company_assistant.config import load_settings
from company_assistant.models import Link, Reminder, ReminderStatus, Task, TaskPriority, TaskStatus

ALLOWED_CHAT = -1005550001
ADMIN_ID = 100
CREATOR_ID = 200
ASSIGNEE_ID = 300
OTHER_ID = 400


def _settings(tmp_path: Path):
    return load_settings(
        {
            "BOT_TOKEN": "123456789:TEST_TOKEN_SECRET_VALUE_ABCDEF",
            "ALLOWED_CHAT_ID": str(ALLOWED_CHAT),
            "ADMIN_USER_IDS": str(ADMIN_ID),
            "DATABASE_PATH": str(tmp_path / "auth.sqlite3"),
        }
    )


def _msg_update(
    *,
    chat_id: int,
    chat_type: str = "supergroup",
    user_id: int = CREATOR_ID,
    is_bot: bool = False,
    sender_chat_id: int | None = None,
    as_channel_post: bool = False,
) -> Update:
    chat = Chat(id=chat_id, type=chat_type)
    user = User(id=user_id, first_name="Alex", is_bot=is_bot, username="alex")
    sender_chat = Chat(id=sender_chat_id, type="supergroup") if sender_chat_id else None
    msg = Message(
        message_id=10,
        date=datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        chat=chat,
        from_user=None if as_channel_post else user,
        sender_chat=sender_chat,
        text="/tasks",
    )
    if as_channel_post:
        return Update(update_id=1, channel_post=msg)
    return Update(update_id=1, message=msg)


def test_authorize_update_enforces_hard_boundaries(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    # Approved group human passes
    actor, reason = authorize_update(
        _msg_update(chat_id=ALLOWED_CHAT, user_id=CREATOR_ID), settings
    )
    assert actor is not None
    assert reason is None
    assert actor.user_id == CREATOR_ID
    assert actor.is_admin is False

    # Configured admin gets is_admin=True
    admin_actor, _ = authorize_update(_msg_update(chat_id=ALLOWED_CHAT, user_id=ADMIN_ID), settings)
    assert admin_actor is not None and admin_actor.is_admin is True

    # Unauthorized group rejected
    assert authorize_update(_msg_update(chat_id=-1009999999), settings) == (None, "wrong_chat")

    # Private chat rejected
    assert authorize_update(_msg_update(chat_id=CREATOR_ID, chat_type="private"), settings) == (
        None,
        "private_chat",
    )

    # Channel post rejected
    assert authorize_update(
        _msg_update(chat_id=ALLOWED_CHAT, chat_type="channel", as_channel_post=True), settings
    ) == (None, "channel")

    # Anonymous group admin (sender_chat set) rejected
    assert authorize_update(
        _msg_update(chat_id=ALLOWED_CHAT, sender_chat_id=ALLOWED_CHAT), settings
    ) == (None, "anonymous")

    # Telegram GroupAnonymousBot user ID rejected
    assert authorize_update(_msg_update(chat_id=ALLOWED_CHAT, user_id=1087968824), settings) == (
        None,
        "anonymous",
    )

    # Bot actor rejected
    assert authorize_update(
        _msg_update(chat_id=ALLOWED_CHAT, user_id=999, is_bot=True), settings
    ) == (None, "bot")

    # Callback from wrong chat rejected even if user is admin
    wrong_msg = Message(
        message_id=11,
        date=datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        chat=Chat(id=-1007777777, type="supergroup"),
        text="card",
    )
    cb_update = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb1",
            from_user=User(id=ADMIN_ID, first_name="Boss", is_bot=False),
            chat_instance="ci1",
            message=wrong_msg,
            data="t:d:1",
        ),
    )
    assert authorize_update(cb_update, settings) == (None, "wrong_chat")


def test_permission_matrix(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    task = Task(
        id=1,
        chat_id=ALLOWED_CHAT,
        title="Ship page",
        description="",
        status=TaskStatus.OPEN,
        priority=TaskPriority.NORMAL,
        created_by=CREATOR_ID,
        assigned_to=ASSIGNEE_ID,
        due_at_utc=None,
        source_message_id=None,
        source_thread_id=None,
        version=1,
        created_at_utc=1000,
        updated_at_utc=1000,
        completed_at_utc=None,
        completed_by=None,
        deleted_at_utc=None,
    )
    link = Link(
        id=1,
        chat_id=ALLOWED_CHAT,
        title="Docs",
        url="https://example.com",
        url_key="https://example.com",
        created_by=CREATOR_ID,
        source_message_id=None,
        created_at_utc=1000,
        deleted_at_utc=None,
    )
    rem = Reminder(
        id=1,
        chat_id=ALLOWED_CHAT,
        task_id=1,
        created_by=ASSIGNEE_ID,
        thread_id=None,
        due_at_utc=2000,
        status=ReminderStatus.PENDING,
        attempts=0,
        next_attempt_at_utc=2000,
        claim_expires_at_utc=None,
        created_at_utc=1000,
        sent_at_utc=None,
        sent_message_id=None,
        last_error=None,
    )

    # Manage task (assign/edit/deadline/priority/delete): creator or admin only
    assert can_manage_task(CREATOR_ID, task, settings) is True
    assert can_manage_task(ADMIN_ID, task, settings) is True
    assert can_manage_task(ASSIGNEE_ID, task, settings) is False
    assert can_manage_task(OTHER_ID, task, settings) is False

    # Status change & create reminder: creator, assignee, or admin
    assert can_change_task_status(CREATOR_ID, task, settings) is True
    assert can_change_task_status(ASSIGNEE_ID, task, settings) is True
    assert can_change_task_status(ADMIN_ID, task, settings) is True
    assert can_change_task_status(OTHER_ID, task, settings) is False
    assert can_create_reminder(ASSIGNEE_ID, task, settings) is True
    assert can_create_reminder(OTHER_ID, task, settings) is False

    # Cancel reminder: reminder creator or admin
    assert can_cancel_reminder(ASSIGNEE_ID, rem, settings) is True
    assert can_cancel_reminder(ADMIN_ID, rem, settings) is True
    assert can_cancel_reminder(CREATOR_ID, rem, settings) is False
    assert can_cancel_reminder(OTHER_ID, rem, settings) is False

    # Delete link: link creator or admin
    assert can_delete_link(CREATOR_ID, link, settings) is True
    assert can_delete_link(ADMIN_ID, link, settings) is True
    assert can_delete_link(OTHER_ID, link, settings) is False


def test_rate_limiter_sliding_window() -> None:
    current = [datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)]
    rl = RateLimiter(clock=lambda: current[0])

    assert rl.allow("rem", 1, limit=2, window_seconds=60) is True
    assert rl.allow("rem", 1, limit=2, window_seconds=60) is True
    assert rl.allow("rem", 1, limit=2, window_seconds=60) is False
    # Different key unaffected
    assert rl.allow("rem", 2, limit=2, window_seconds=60) is True

    current[0] += timedelta(seconds=61)
    assert rl.allow("rem", 1, limit=2, window_seconds=60) is True
