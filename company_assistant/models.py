from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class TaskStatus(StrEnum):
    OPEN = "OPEN"
    IN_PROGRESS = "IN_PROGRESS"
    DONE = "DONE"


class TaskPriority(StrEnum):
    LOW = "LOW"
    NORMAL = "NORMAL"
    HIGH = "HIGH"


class ReminderStatus(StrEnum):
    PENDING = "PENDING"
    SENDING = "SENDING"
    SENT = "SENT"
    CANCELED = "CANCELED"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class Member:
    chat_id: int
    user_id: int
    username: str | None
    username_norm: str | None
    display_name: str
    first_seen_at_utc: int
    last_seen_at_utc: int
    membership_status: str


@dataclass(frozen=True, slots=True)
class Task:
    id: int
    chat_id: int
    title: str
    description: str
    status: TaskStatus
    priority: TaskPriority
    created_by: int | None
    assigned_to: int | None
    due_at_utc: int | None
    source_message_id: int | None
    source_thread_id: int | None
    version: int
    created_at_utc: int
    updated_at_utc: int
    completed_at_utc: int | None
    completed_by: int | None
    deleted_at_utc: int | None


@dataclass(frozen=True, slots=True)
class Link:
    id: int
    chat_id: int
    title: str
    url: str
    url_key: str
    created_by: int | None
    source_message_id: int | None
    created_at_utc: int
    deleted_at_utc: int | None


@dataclass(frozen=True, slots=True)
class Reminder:
    id: int
    chat_id: int
    task_id: int | None
    created_by: int | None
    thread_id: int | None
    due_at_utc: int
    status: ReminderStatus
    attempts: int
    next_attempt_at_utc: int
    claim_expires_at_utc: int | None
    created_at_utc: int
    sent_at_utc: int | None
    sent_message_id: int | None
    last_error: str | None
    note: str | None = None


@dataclass(frozen=True, slots=True)
class PendingAction:
    token: str
    chat_id: int
    actor_user_id: int
    action_type: str
    target_id: int | None
    payload: str | None
    expires_at_utc: int
    consumed_at_utc: int | None
    created_at_utc: int


@dataclass(frozen=True, slots=True)
class SearchResult:
    kind: str  # "task" or "link"
    id: int
    title: str
    task: Task | None = None
    link: Link | None = None
