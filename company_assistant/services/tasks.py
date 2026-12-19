from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass, field

from company_assistant.auth import (
    AuthorizedActor,
    can_change_task_status,
    can_manage_task,
)
from company_assistant.config import Settings
from company_assistant.db import Database
from company_assistant.models import Member, PendingAction, Task, TaskPriority, TaskStatus
from company_assistant.repositories.members import MemberRepository
from company_assistant.repositories.tasks import TaskRepository
from company_assistant.time_utils import Clock, parse_deadline, to_epoch, utc_now

MAX_TITLE_LEN = 160
MAX_FULL_TASK_LEN = 4000
CONFIRMATION_TTL_SECONDS = 300

MemberStatusFetcher = Callable[[int, int], Awaitable[str | None]]


class TaskError(Exception):
    """Base domain error for task operations."""


class ValidationError(TaskError):
    """Invalid user input."""


class AuthorizationError(TaskError):
    """Actor is not allowed to perform this action."""


class NotFoundError(TaskError):
    """Target record does not exist or was deleted."""


@dataclass(frozen=True, slots=True)
class PageResult:
    items: list[Task]
    total: int
    page: int
    total_pages: int
    members: dict[int, Member]
    positions: dict[int, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class TaskDetails:
    task: Task
    creator: Member | None
    assignee: Member | None
    completed_by: Member | None


def split_task_text(raw: str) -> tuple[str, str]:
    """Validate and split raw task text into (title, description).

    First non-empty line becomes title (1..160 chars). Remaining lines become description.
    Full text is capped at 4000 chars. Rejects overly long input with actionable guidance
    rather than silently dropping text.
    """
    cleaned = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        raise ValidationError(
            "Task text cannot be empty. Usage: /task Complete the landing page (or reply to a text message with /task)."
        )
    if len(cleaned) > MAX_FULL_TASK_LEN:
        raise ValidationError(
            f"Task text is too long ({len(cleaned)} characters; maximum is {MAX_FULL_TASK_LEN}). "
            "Please shorten the details and try again."
        )

    lines = cleaned.split("\n")
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is None:
        raise ValidationError("Task text cannot be empty.")

    title = lines[first_idx].strip()
    if len(title) > MAX_TITLE_LEN:
        raise ValidationError(
            f"The first line (task title) is {len(title)} characters; maximum is {MAX_TITLE_LEN}. "
            "Put a short title on the first line and add longer details on the next line."
        )

    remainder = "\n".join(lines[first_idx + 1 :]).strip()
    return title, remainder


class TaskService:
    def __init__(
        self,
        db: Database,
        tasks: TaskRepository,
        members: MemberRepository,
        settings: Settings,
        *,
        clock: Clock = utc_now,
    ) -> None:
        self._db = db
        self._tasks = tasks
        self._members = members
        self._settings = settings
        self._clock = clock
        self._task_locks: dict[int, asyncio.Lock] = {}

    def get_task_lock(self, task_id: int) -> asyncio.Lock:
        lock = self._task_locks.get(task_id)
        if lock is None:
            lock = asyncio.Lock()
            self._task_locks[task_id] = lock
        return lock

    def _now_ts(self) -> int:
        return to_epoch(self._clock())

    async def record_actor(self, actor: AuthorizedActor) -> Member:
        return await self._members.upsert_member(
            chat_id=actor.chat_id,
            user_id=actor.user_id,
            username=actor.username,
            display_name=actor.display_name,
            now_ts=self._now_ts(),
        )

    async def create_task(
        self,
        actor: AuthorizedActor,
        raw_text: str,
        *,
        source_message_id: int | None = None,
        source_thread_id: int | None = None,
        operation_key: str | None = None,
    ) -> tuple[Task, bool]:
        title, description = split_task_text(raw_text)
        now_ts = self._now_ts()
        await self._members.upsert_member(
            chat_id=actor.chat_id,
            user_id=actor.user_id,
            username=actor.username,
            display_name=actor.display_name,
            now_ts=now_ts,
        )
        return await self._tasks.create_task(
            chat_id=actor.chat_id,
            title=title,
            description=description,
            created_by=actor.user_id,
            now_ts=now_ts,
            source_message_id=source_message_id,
            source_thread_id=source_thread_id if source_thread_id is not None else actor.thread_id,
            operation_key=operation_key,
        )

    async def get_task_details(self, chat_id: int, task_id: int) -> TaskDetails:
        task = await self._tasks.get_task(chat_id, task_id)
        if task is None:
            raise NotFoundError(f"Task #{task_id} was not found (or has been deleted).")
        user_ids = {
            uid for uid in (task.created_by, task.assigned_to, task.completed_by) if uid is not None
        }
        member_map = await self._members.get_members_by_ids(chat_id, user_ids)
        return TaskDetails(
            task=task,
            creator=member_map.get(task.created_by) if task.created_by is not None else None,
            assignee=member_map.get(task.assigned_to) if task.assigned_to is not None else None,
            completed_by=member_map.get(task.completed_by)
            if task.completed_by is not None
            else None,
        )

    async def list_board(
        self,
        chat_id: int,
        *,
        page: int = 1,
        pending_only: bool = False,
        completed_only: bool = False,
        assigned_to: int | None = None,
    ) -> PageResult:
        if page < 1:
            raise ValidationError("Page number must be a positive integer (1 or greater).")
        page_size = self._settings.page_size
        offset = (page - 1) * page_size
        items, total = await self._tasks.list_tasks(
            chat_id,
            pending_only=pending_only,
            completed_only=completed_only,
            assigned_to=assigned_to,
            limit=page_size,
            offset=offset,
        )
        total_pages = max(1, (total + page_size - 1) // page_size)
        if page > total_pages and total > 0:
            page = total_pages
            offset = (page - 1) * page_size
            items, total = await self._tasks.list_tasks(
                chat_id,
                pending_only=pending_only,
                completed_only=completed_only,
                assigned_to=assigned_to,
                limit=page_size,
                offset=offset,
            )

        user_ids: set[int] = set()
        for t in items:
            if t.assigned_to is not None:
                user_ids.add(t.assigned_to)
            if t.created_by is not None:
                user_ids.add(t.created_by)
            if t.completed_by is not None:
                user_ids.add(t.completed_by)
        member_map = await self._members.get_members_by_ids(chat_id, user_ids)
        positions = {} if completed_only else await self._tasks.get_active_positions(chat_id)
        return PageResult(
            items=items,
            total=total,
            page=page,
            total_pages=total_pages,
            members=member_map,
            positions=positions,
        )

    async def get_task_position(self, chat_id: int, task_id: int) -> int | None:
        return await self._tasks.get_active_position(chat_id, task_id)

    async def resolve_active_task(self, chat_id: int, number: int) -> Task:
        """Resolve an active task by its 1-based /tasks display number."""
        if number < 1:
            raise ValidationError("Task number must be 1 or greater.")
        task = await self._tasks.get_by_position(chat_id, number)
        if task is None:
            total = await self._tasks.count_active(chat_id)
            if total == 0:
                raise NotFoundError("There are no active tasks.")
            raise NotFoundError(
                f"Task #{number} does not exist. There are currently {total} active task"
                f"{'s' if total != 1 else ''} (use 1–{total})."
            )
        return task

    async def remove_task_by_number(
        self, actor: AuthorizedActor, number: int
    ) -> tuple[Task, int, int]:
        """Soft-delete the Nth active task (1-based) so remaining tasks shift up automatically.

        Returns (removed_task, remaining_active_count, canceled_reminders_count).
        """
        task = await self.resolve_active_task(actor.chat_id, number)
        async with self.get_task_lock(task.id):
            fresh = await self._tasks.get_task(actor.chat_id, task.id)
            if fresh is None or fresh.status == TaskStatus.DONE:
                raise NotFoundError(f"Task #{number} was already removed or completed.")
            if not can_manage_task(actor.user_id, fresh, self._settings):
                raise AuthorizationError(
                    f"Only the creator of task #{number} or a configured admin can remove it."
                )
            deleted, canceled = await self._tasks.soft_delete_task(
                chat_id=actor.chat_id,
                task_id=fresh.id,
                actor_user_id=actor.user_id,
                now_ts=self._now_ts(),
            )
            if not deleted:
                raise NotFoundError(f"Task #{number} was already removed.")
            remaining = await self._tasks.count_active(actor.chat_id)
            return fresh, remaining, canceled

    async def resolve_member_by_token(
        self,
        chat_id: int,
        target: str,
        *,
        verify_member_fn: MemberStatusFetcher | None = None,
    ) -> Member:
        """Resolve an assignee from `@username` or numeric user ID using the observed registry."""
        raw = target.strip()
        if not raw:
            raise ValidationError(
                "Specify a member via @username, numeric user ID, or reply to their message."
            )

        if raw.startswith("@"):
            matches = await self._members.find_by_username(chat_id, raw)
            if not matches:
                raise NotFoundError(
                    f"No known group member matches {raw}. Ask them to run /whoami in this group, "
                    "or reply to one of their messages with /assign <task_id>."
                )
            if len(matches) > 1:
                raise ValidationError(
                    f"Username {raw} matches multiple historical member records in this group. "
                    "Use their numeric user ID (from /members) or reply directly to their message."
                )
            member = matches[0]
        else:
            try:
                user_id = int(raw)
            except ValueError as exc:
                raise ValidationError(
                    f"Could not parse member {raw!r}. Use @username, a numeric user ID, or reply to their message."
                ) from exc
            if user_id <= 0:
                raise ValidationError("User ID must be a positive integer.")
            member = await self._members.get_member(chat_id, user_id)
            if member is None:
                raise NotFoundError(
                    f"User ID {user_id} is not in this group's known member list yet. "
                    "Ask them to run /whoami in this group, or reply to one of their messages with /assign <task_id>."
                )

        return await self._verify_membership(member, verify_member_fn=verify_member_fn)

    async def verify_and_upsert_member(
        self,
        *,
        chat_id: int,
        user_id: int,
        username: str | None,
        display_name: str,
        verify_member_fn: MemberStatusFetcher | None = None,
    ) -> Member:
        """Register a directly observed group member (e.g. from reply or text_mention) and verify."""
        now_ts = self._now_ts()
        member = await self._members.upsert_member(
            chat_id=chat_id,
            user_id=user_id,
            username=username,
            display_name=display_name,
            now_ts=now_ts,
        )
        return await self._verify_membership(member, verify_member_fn=verify_member_fn)

    async def _verify_membership(
        self,
        member: Member,
        *,
        verify_member_fn: MemberStatusFetcher | None,
    ) -> Member:
        now_ts = self._now_ts()
        if verify_member_fn is not None:
            live_status = await verify_member_fn(member.chat_id, member.user_id)
            if live_status is not None:
                await self._members.set_membership_status(
                    chat_id=member.chat_id,
                    user_id=member.user_id,
                    status=live_status,
                    now_ts=now_ts,
                )
                refreshed = await self._members.get_member(member.chat_id, member.user_id)
                if refreshed is not None:
                    member = refreshed

        if member.membership_status in ("left", "kicked"):
            raise ValidationError(
                f"{member.display_name} is no longer an active member of this group ({member.membership_status})."
            )
        return member

    async def assign_task(
        self,
        actor: AuthorizedActor,
        task_id: int,
        target_member: Member,
        *,
        operation_key: str | None = None,
    ) -> tuple[Task, bool]:
        if target_member.chat_id != actor.chat_id:
            raise AuthorizationError("Cross-group assignment is not allowed.")
        async with self.get_task_lock(task_id):
            task = await self._tasks.get_task(actor.chat_id, task_id)
            if task is None:
                raise NotFoundError(f"Task #{task_id} was not found.")
            if not can_manage_task(actor.user_id, task, self._settings):
                raise AuthorizationError(
                    f"Only the creator of Task #{task_id} or a configured admin can assign it."
                )
            updated, changed = await self._tasks.assign_task(
                chat_id=actor.chat_id,
                task_id=task_id,
                assignee_user_id=target_member.user_id,
                actor_user_id=actor.user_id,
                now_ts=self._now_ts(),
                operation_key=operation_key,
            )
            if updated is None:
                raise NotFoundError(f"Task #{task_id} was not found.")
            return updated, changed

    async def start_task(self, actor: AuthorizedActor, task_id: int) -> tuple[Task, bool]:
        async with self.get_task_lock(task_id):
            task = await self._tasks.get_task(actor.chat_id, task_id)
            if task is None:
                raise NotFoundError(f"Task #{task_id} was not found.")
            if not can_change_task_status(actor.user_id, task, self._settings):
                raise AuthorizationError(
                    f"Only the creator, assignee, or an admin can start Task #{task_id}."
                )
            if task.status == TaskStatus.DONE:
                raise ValidationError(
                    f"Task #{task_id} is already completed. Use /reopen {task_id} before starting it again."
                )
            if task.status == TaskStatus.IN_PROGRESS:
                return task, False
            updated, changed, _ = await self._tasks.set_status(
                chat_id=actor.chat_id,
                task_id=task_id,
                new_status=TaskStatus.IN_PROGRESS,
                actor_user_id=actor.user_id,
                now_ts=self._now_ts(),
            )
            assert updated is not None
            return updated, changed

    async def complete_task(self, actor: AuthorizedActor, task_id: int) -> tuple[Task, bool, int]:
        async with self.get_task_lock(task_id):
            task = await self._tasks.get_task(actor.chat_id, task_id)
            if task is None:
                raise NotFoundError(f"Task #{task_id} was not found.")
            if not can_change_task_status(actor.user_id, task, self._settings):
                raise AuthorizationError(
                    f"Only the creator, assignee, or an admin can complete Task #{task_id}."
                )
            if task.status == TaskStatus.DONE:
                return task, False, 0
            updated, changed, canceled = await self._tasks.set_status(
                chat_id=actor.chat_id,
                task_id=task_id,
                new_status=TaskStatus.DONE,
                actor_user_id=actor.user_id,
                now_ts=self._now_ts(),
            )
            assert updated is not None
            return updated, changed, canceled

    async def clear_active_tasks(self, actor: AuthorizedActor) -> tuple[list[Task], int, int]:
        """Archive all active tasks the actor is authorized to complete.

        Returns (cleared_tasks, canceled_reminders_count, skipped_unauthorized_count).
        """
        active_ids = sorted((await self._tasks.get_active_positions(actor.chat_id)).keys())
        if not active_ids:
            return [], 0, 0

        async with AsyncExitStack() as stack:
            for tid in active_ids:
                await stack.enter_async_context(self.get_task_lock(tid))

            allowed_ids: list[int] = []
            skipped = 0
            for tid in active_ids:
                task = await self._tasks.get_task(actor.chat_id, tid)
                if task is None or task.status == TaskStatus.DONE:
                    continue
                if can_change_task_status(actor.user_id, task, self._settings):
                    allowed_ids.append(tid)
                else:
                    skipped += 1

            if not allowed_ids:
                if skipped:
                    raise AuthorizationError(
                        "Only a task's creator, assignee, or a configured admin can clear those tasks."
                    )
                return [], 0, 0

            cleared, canceled = await self._tasks.complete_tasks(
                chat_id=actor.chat_id,
                task_ids=allowed_ids,
                actor_user_id=actor.user_id,
                now_ts=self._now_ts(),
            )
            return cleared, canceled, skipped

    async def reopen_task(self, actor: AuthorizedActor, task_id: int) -> tuple[Task, bool]:
        async with self.get_task_lock(task_id):
            task = await self._tasks.get_task(actor.chat_id, task_id)
            if task is None:
                raise NotFoundError(f"Task #{task_id} was not found.")
            if not can_change_task_status(actor.user_id, task, self._settings):
                raise AuthorizationError(
                    f"Only the creator, assignee, or an admin can reopen Task #{task_id}."
                )
            if task.status != TaskStatus.DONE:
                return task, False
            updated, changed, _ = await self._tasks.set_status(
                chat_id=actor.chat_id,
                task_id=task_id,
                new_status=TaskStatus.OPEN,
                actor_user_id=actor.user_id,
                now_ts=self._now_ts(),
            )
            assert updated is not None
            return updated, changed

    async def set_deadline(
        self,
        actor: AuthorizedActor,
        task_id: int,
        raw_deadline: str,
    ) -> tuple[Task, bool]:
        """Set task deadline. Returns (updated_task, is_past_overdue)."""
        due_utc = parse_deadline(raw_deadline, self._settings.tz, self._settings.timezone_name)
        now_ts = self._now_ts()
        async with self.get_task_lock(task_id):
            task = await self._tasks.get_task(actor.chat_id, task_id)
            if task is None:
                raise NotFoundError(f"Task #{task_id} was not found.")
            if not can_manage_task(actor.user_id, task, self._settings):
                raise AuthorizationError(
                    f"Only the creator of Task #{task_id} or an admin can set its deadline."
                )
            updated = await self._tasks.set_deadline(
                chat_id=actor.chat_id,
                task_id=task_id,
                due_at_utc=due_utc,
                actor_user_id=actor.user_id,
                now_ts=now_ts,
            )
            assert updated is not None
            return updated, due_utc < now_ts

    async def edit_task(self, actor: AuthorizedActor, task_id: int, raw_text: str) -> Task:
        title, description = split_task_text(raw_text)
        async with self.get_task_lock(task_id):
            task = await self._tasks.get_task(actor.chat_id, task_id)
            if task is None:
                raise NotFoundError(f"Task #{task_id} was not found.")
            if not can_manage_task(actor.user_id, task, self._settings):
                raise AuthorizationError(
                    f"Only the creator of Task #{task_id} or an admin can edit it."
                )
            updated = await self._tasks.edit_text(
                chat_id=actor.chat_id,
                task_id=task_id,
                title=title,
                description=description,
                actor_user_id=actor.user_id,
                now_ts=self._now_ts(),
            )
            assert updated is not None
            return updated

    async def set_priority(
        self,
        actor: AuthorizedActor,
        task_id: int,
        raw_priority: str,
    ) -> tuple[Task, bool]:
        norm = raw_priority.strip().upper()
        try:
            priority = TaskPriority(norm)
        except ValueError as exc:
            raise ValidationError("Invalid priority. Choose one of: low, normal, high.") from exc

        async with self.get_task_lock(task_id):
            task = await self._tasks.get_task(actor.chat_id, task_id)
            if task is None:
                raise NotFoundError(f"Task #{task_id} was not found.")
            if not can_manage_task(actor.user_id, task, self._settings):
                raise AuthorizationError(
                    f"Only the creator of Task #{task_id} or an admin can change its priority."
                )
            updated, changed = await self._tasks.set_priority(
                chat_id=actor.chat_id,
                task_id=task_id,
                priority=priority,
                actor_user_id=actor.user_id,
                now_ts=self._now_ts(),
            )
            assert updated is not None
            return updated, changed

    async def request_delete(
        self,
        actor: AuthorizedActor,
        task_id: int,
    ) -> tuple[Task, PendingAction]:
        task = await self._tasks.get_task(actor.chat_id, task_id)
        if task is None:
            raise NotFoundError(f"Task #{task_id} was not found.")
        if not can_manage_task(actor.user_id, task, self._settings):
            raise AuthorizationError(
                f"Only the creator of Task #{task_id} or an admin can delete it."
            )
        pending = await self._db.create_pending_action(
            chat_id=actor.chat_id,
            actor_user_id=actor.user_id,
            action_type="delete_task",
            target_id=task_id,
            payload=None,
            now_ts=self._now_ts(),
            ttl_seconds=CONFIRMATION_TTL_SECONDS,
        )
        return task, pending

    async def confirm_delete(
        self,
        actor: AuthorizedActor,
        token: str,
    ) -> tuple[int, int]:
        """Confirm and soft-delete a task. Returns (task_id, canceled_reminders)."""
        now_ts = self._now_ts()
        pending = await self._db.get_pending_action(token, chat_id=actor.chat_id)
        if pending is None or pending.action_type != "delete_task" or pending.target_id is None:
            raise NotFoundError("This confirmation request is invalid or no longer exists.")
        if pending.actor_user_id != actor.user_id:
            raise AuthorizationError("Only the user who requested this deletion can confirm it.")
        if pending.consumed_at_utc is not None:
            raise ValidationError("This confirmation has already been used.")
        if pending.expires_at_utc <= now_ts:
            raise ValidationError(
                "This confirmation has expired. Run /delete again if still needed."
            )

        task_id = pending.target_id
        async with self.get_task_lock(task_id):
            task = await self._tasks.get_task(actor.chat_id, task_id)
            if task is None:
                raise NotFoundError(f"Task #{task_id} was already deleted.")
            if not can_manage_task(actor.user_id, task, self._settings):
                raise AuthorizationError(f"You are no longer authorized to delete Task #{task_id}.")
            deleted, canceled = await self._tasks.soft_delete_task(
                chat_id=actor.chat_id,
                task_id=task_id,
                actor_user_id=actor.user_id,
                now_ts=now_ts,
                confirmation_token=token,
            )
            if not deleted:
                raise ValidationError("This confirmation expired or was already processed.")
            return task_id, canceled
