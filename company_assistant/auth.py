from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

from telegram import Update, User

from company_assistant.config import Settings
from company_assistant.models import Link, Reminder, Task
from company_assistant.time_utils import Clock, to_epoch, utc_now

if TYPE_CHECKING:
    pass

# Telegram special pseudo-user IDs that do not represent an attributable human group member.
_TELEGRAM_ANON_ADMIN_ID = 1087968824
_TELEGRAM_SERVICE_ID = 777000
_ALLOWED_GROUP_TYPES = frozenset({"group", "supergroup"})


@dataclass(frozen=True, slots=True)
class AuthorizedActor:
    chat_id: int
    user_id: int
    username: str | None
    display_name: str
    is_admin: bool
    thread_id: int | None


def extract_display_name(user: User) -> str:
    """Derive a clean, bounded display name from a Telegram User object."""
    full = (user.full_name or "").strip()
    if full:
        return full[:120]
    if user.username:
        return f"@{user.username}"[:120]
    return f"User {user.id}"


def is_valid_human_user(user: User | None) -> bool:
    """Return True only for attributable human Telegram user accounts."""
    if user is None:
        return False
    if user.is_bot:
        return False
    return user.id > 0 and user.id not in (_TELEGRAM_ANON_ADMIN_ID, _TELEGRAM_SERVICE_ID)


def authorize_update(
    update: Update,
    settings: Settings,
) -> tuple[AuthorizedActor | None, str | None]:
    """Evaluate group allowlist and human-actor boundary BEFORE any database access.

    Returns (AuthorizedActor, None) when authorized, or (None, denial_reason) otherwise.
    """
    if update.channel_post is not None or update.edited_channel_post is not None:
        return None, "channel"

    chat = update.effective_chat
    if chat is None:
        return None, "no_chat"

    if chat.type == "private":
        return None, "private_chat"

    if chat.type not in _ALLOWED_GROUP_TYPES or chat.id != settings.allowed_chat_id:
        return None, "wrong_chat"

    thread_id: int | None = None
    if update.callback_query is not None:
        cb_msg = update.callback_query.message
        if cb_msg is None or cb_msg.chat is None or cb_msg.chat.id != settings.allowed_chat_id:
            return None, "wrong_chat"
        thread_id = getattr(cb_msg, "message_thread_id", None)
        user = update.callback_query.from_user
    elif update.effective_message is not None:
        msg = update.effective_message
        if msg.sender_chat is not None:
            return None, "anonymous"
        thread_id = msg.message_thread_id if msg.is_topic_message else None
        user = msg.from_user
    else:
        return None, "unsupported_update"

    if not is_valid_human_user(user):
        if user is not None and user.id in (_TELEGRAM_ANON_ADMIN_ID, _TELEGRAM_SERVICE_ID):
            return None, "anonymous"
        if user is not None and user.is_bot:
            return None, "bot"
        return None, "no_user"

    assert user is not None
    return (
        AuthorizedActor(
            chat_id=chat.id,
            user_id=user.id,
            username=user.username,
            display_name=extract_display_name(user),
            is_admin=is_admin(user.id, settings),
            thread_id=thread_id,
        ),
        None,
    )


def is_admin(user_id: int, settings: Settings) -> bool:
    return user_id in settings.admin_user_ids


def can_manage_task(user_id: int, task: Task, settings: Settings) -> bool:
    """Assign/reassign, edit text, set deadline/priority, delete task."""
    return is_admin(user_id, settings) or (
        task.created_by is not None and task.created_by == user_id
    )


def can_change_task_status(user_id: int, task: Task, settings: Settings) -> bool:
    """Start, complete, or reopen task."""
    return (
        is_admin(user_id, settings)
        or (task.created_by is not None and task.created_by == user_id)
        or (task.assigned_to is not None and task.assigned_to == user_id)
    )


def can_create_reminder(user_id: int, task: Task, settings: Settings) -> bool:
    """Schedule a reminder on a task (creator, current assignee, or configured admin)."""
    return can_change_task_status(user_id, task, settings)


def can_cancel_reminder(user_id: int, reminder: Reminder, settings: Settings) -> bool:
    """Cancel an unsent reminder (reminder creator or configured admin)."""
    return is_admin(user_id, settings) or (
        reminder.created_by is not None and reminder.created_by == user_id
    )


def can_delete_link(user_id: int, link: Link, settings: Settings) -> bool:
    """Delete a saved link (link creator or configured admin)."""
    return is_admin(user_id, settings) or (
        link.created_by is not None and link.created_by == user_id
    )


class RateLimiter:
    """Simple sliding-window per-key rate limiter for single-process deployment.

    ponytail: in-memory deque limiter resets on restart and is bounded to single-process polling;
    move to SQLite/Redis only if multi-instance horizontal scaling is ever introduced.
    """

    def __init__(self, clock: Clock = utc_now) -> None:
        self._clock = clock
        self._buckets: dict[tuple[str, str], deque[int]] = {}

    def allow(self, bucket: str, key: int | str, *, limit: int, window_seconds: int) -> bool:
        now = to_epoch(self._clock())
        cutoff = now - window_seconds
        full_key = (bucket, str(key))
        events = self._buckets.setdefault(full_key, deque())
        while events and events[0] <= cutoff:
            events.popleft()
        if len(events) >= limit:
            return False
        events.append(now)
        return True
