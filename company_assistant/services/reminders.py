from __future__ import annotations

import html
import logging
import math
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Protocol

from telegram import LinkPreviewOptions, Message
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut

from company_assistant.auth import (
    AuthorizedActor,
    RateLimiter,
    can_cancel_reminder,
    can_create_reminder,
    is_admin,
)
from company_assistant.config import Settings, sanitize_secret
from company_assistant.models import Member, Reminder, Task, TaskStatus
from company_assistant.repositories.members import MemberRepository
from company_assistant.repositories.reminders import ReminderLimitError, ReminderRepository
from company_assistant.repositories.tasks import TaskRepository
from company_assistant.services.tasks import (
    AuthorizationError,
    NotFoundError,
    TaskService,
    ValidationError,
)
from company_assistant.time_utils import (
    Clock,
    format_local,
    format_local_short,
    parse_reminder_time,
    to_epoch,
    utc_now,
)

logger = logging.getLogger(__name__)

MAX_REMINDER_ATTEMPTS = 8
MAX_REMINDERS_PER_TASK = 10
MAX_REMINDERS_PER_USER = 50
MAX_REMINDER_NOTE_LEN = 500
REMINDER_CREATE_LIMIT_PER_MIN = 5
LEASE_SECONDS = 60
BATCH_SIZE = 20


class ReminderError(ValidationError):
    """Raised when reminder scheduling or cancellation fails validation."""


class MessageSender(Protocol):
    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        message_thread_id: int | None = None,
        link_preview_options: LinkPreviewOptions | None = None,
    ) -> Message: ...


@dataclass(frozen=True, slots=True)
class ReminderPageResult:
    items: list[tuple[Reminder, Task | None]]
    total: int
    page: int
    total_pages: int


@dataclass(frozen=True, slots=True)
class WorkerRunStats:
    recovered: int = 0
    claimed: int = 0
    sent: int = 0
    canceled: int = 0
    retried: int = 0
    failed: int = 0


def _format_member_reference(member: Member | None, user_id: int | None) -> str:
    if member is not None:
        label = html.escape(member.display_name)
        return f'<a href="tg://user?id={member.user_id}">{label}</a>'
    if user_id is not None:
        return f'<a href="tg://user?id={user_id}">User {user_id}</a>'
    return "Unassigned"


def format_reminder_notification(
    reminder: Reminder,
    task: Task | None,
    *,
    assignee: Member | None,
    creator: Member | None,
    settings: Settings,
) -> str:
    """Format a concise group reminder with stable reminder ID for traceability."""
    if task is None:
        note_text = reminder.note or "Reminder"
        target_part = (
            f" · {_format_member_reference(creator, reminder.created_by)}"
            if reminder.created_by is not None
            else ""
        )
        return (
            f"⏰ <b>Reminder #{reminder.id}</b>{target_part}\n\n"
            f"<blockquote><b>{html.escape(note_text)}</b></blockquote>"
        )

    if task.assigned_to is not None:
        target_line = f"Assigned to {_format_member_reference(assignee, task.assigned_to)}"
    elif task.created_by is not None:
        target_line = (
            f"Created by {_format_member_reference(creator, task.created_by)} (unassigned)"
        )
    else:
        target_line = "Unassigned"

    body = [f"<b>{html.escape(task.title)}</b>"]
    if task.due_at_utc is not None:
        due_fallback = html.escape(
            format_local_short(task.due_at_utc, settings.tz, settings.timezone_name)
        )
        body.append(
            f'Due: <tg-time unix="{int(task.due_at_utc)}" format="wDT">{due_fallback}</tg-time>'
        )

    return (
        f"⏰ <b>Reminder #{reminder.id} · Task #{task.id}</b>\n"
        f"{target_line}\n\n"
        f"<blockquote>{chr(10).join(body)}</blockquote>"
    )


class ReminderService:
    def __init__(
        self,
        reminders: ReminderRepository,
        tasks: TaskRepository,
        members: MemberRepository,
        task_service: TaskService,
        settings: Settings,
        *,
        rate_limiter: RateLimiter | None = None,
        clock: Clock = utc_now,
    ) -> None:
        self._reminders = reminders
        self._tasks = tasks
        self._members = members
        self._task_service = task_service
        self._settings = settings
        self._rate_limiter = rate_limiter or RateLimiter(clock=clock)
        self._clock = clock

    def _now_ts(self) -> int:
        return to_epoch(self._clock())

    def _enforce_create_rate_limit(self, actor: AuthorizedActor) -> None:
        if not self._rate_limiter.allow(
            "reminder_create",
            actor.user_id,
            limit=REMINDER_CREATE_LIMIT_PER_MIN,
            window_seconds=60,
        ):
            raise ReminderError(
                f"Rate limit reached: you can create at most {REMINDER_CREATE_LIMIT_PER_MIN} "
                "reminders per minute. Please wait briefly and try again."
            )

    async def schedule_reminder(
        self,
        actor: AuthorizedActor,
        task_id: int,
        raw_when: str,
        *,
        operation_key: str | None = None,
    ) -> tuple[Reminder, Task, bool]:
        now_dt = self._clock()
        due_utc = parse_reminder_time(
            raw_when, now_dt, self._settings.tz, self._settings.timezone_name
        )

        async with self._task_service.get_task_lock(task_id):
            task = await self._tasks.get_task(actor.chat_id, task_id)
            if task is None:
                raise NotFoundError(f"Task #{task_id} was not found.")
            if not can_create_reminder(actor.user_id, task, self._settings):
                raise AuthorizationError(
                    f"Only the creator, assignee, or an admin can set a reminder on Task #{task_id}."
                )
            if task.status == TaskStatus.DONE:
                raise ReminderError(
                    f"Task #{task_id} is already completed. Reopen it first if you need a reminder."
                )

            self._enforce_create_rate_limit(actor)

            thread_id = actor.thread_id if actor.thread_id is not None else task.source_thread_id
            try:
                reminder, created = await self._reminders.create_reminder(
                    chat_id=actor.chat_id,
                    task_id=task_id,
                    created_by=actor.user_id,
                    due_at_utc=due_utc,
                    now_ts=to_epoch(now_dt),
                    thread_id=thread_id,
                    max_per_task=MAX_REMINDERS_PER_TASK,
                    max_per_user=MAX_REMINDERS_PER_USER,
                    operation_key=operation_key,
                )
            except ReminderLimitError as exc:
                raise ReminderError(str(exc)) from exc
            return reminder, task, created

    async def schedule_quick_reminder(
        self,
        actor: AuthorizedActor,
        raw_when: str,
        raw_note: str,
        *,
        operation_key: str | None = None,
    ) -> tuple[Reminder, bool]:
        note = raw_note.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not note:
            raise ReminderError(
                "Please provide a reminder message (e.g. /remindme 1h30m Check BTC trade)."
            )
        if len(note) > MAX_REMINDER_NOTE_LEN:
            raise ReminderError(
                f"Reminder message is too long ({len(note)} characters; maximum is {MAX_REMINDER_NOTE_LEN})."
            )

        now_dt = self._clock()
        due_utc = parse_reminder_time(
            raw_when, now_dt, self._settings.tz, self._settings.timezone_name
        )
        self._enforce_create_rate_limit(actor)

        try:
            return await self._reminders.create_reminder(
                chat_id=actor.chat_id,
                task_id=None,
                note=note,
                created_by=actor.user_id,
                due_at_utc=due_utc,
                now_ts=to_epoch(now_dt),
                thread_id=actor.thread_id,
                max_per_user=MAX_REMINDERS_PER_USER,
                operation_key=operation_key,
            )
        except ReminderLimitError as exc:
            raise ReminderError(str(exc)) from exc

    async def list_upcoming(self, actor: AuthorizedActor, *, page: int = 1) -> ReminderPageResult:
        if page < 1:
            raise ValidationError("Page number must be a positive integer (1 or greater).")
        page_size = self._settings.page_size
        offset = (page - 1) * page_size
        owner_filter = None if is_admin(actor.user_id, self._settings) else actor.user_id
        reminders, total = await self._reminders.list_upcoming(
            actor.chat_id,
            created_by=owner_filter,
            limit=page_size,
            offset=offset,
        )
        total_pages = max(1, (total + page_size - 1) // page_size)
        if page > total_pages and total > 0:
            page = total_pages
            offset = (page - 1) * page_size
            reminders, total = await self._reminders.list_upcoming(
                actor.chat_id,
                created_by=owner_filter,
                limit=page_size,
                offset=offset,
            )

        items: list[tuple[Reminder, Task | None]] = []
        for rem in reminders:
            task = (
                await self._tasks.get_task(actor.chat_id, rem.task_id)
                if rem.task_id is not None
                else None
            )
            items.append((rem, task))
        return ReminderPageResult(items=items, total=total, page=page, total_pages=total_pages)

    async def cancel_reminder(
        self,
        actor: AuthorizedActor,
        reminder_id: int,
    ) -> tuple[Reminder, bool]:
        reminder = await self._reminders.get_reminder(actor.chat_id, reminder_id)
        if reminder is None:
            raise NotFoundError(f"Reminder #{reminder_id} was not found.")
        if not can_cancel_reminder(actor.user_id, reminder, self._settings):
            raise AuthorizationError(
                f"Only the creator of Reminder #{reminder_id} or an admin can cancel it."
            )
        async with AsyncExitStack() as stack:
            if reminder.task_id is not None:
                await stack.enter_async_context(self._task_service.get_task_lock(reminder.task_id))
            updated, changed = await self._reminders.cancel_reminder(
                chat_id=actor.chat_id,
                reminder_id=reminder_id,
                actor_user_id=actor.user_id,
                now_ts=self._now_ts(),
            )
            assert updated is not None
            return updated, changed

    async def process_due_reminders(self, sender: MessageSender) -> WorkerRunStats:
        """Recover expired leases, atomically claim due reminders, and deliver with backoff.

        Delivery semantics are at-least-once: if the process crashes after Telegram accepts
        sendMessage but before mark_sent commits, lease recovery may redeliver with the same
        Reminder #ID.
        """
        now_ts = self._now_ts()
        recovered = await self._reminders.recover_expired_claims(now_ts)
        claimed = await self._reminders.claim_due_batch(
            chat_id=self._settings.allowed_chat_id,
            now_ts=now_ts,
            lease_seconds=LEASE_SECONDS,
            batch_size=BATCH_SIZE,
        )

        sent = canceled = retried = failed = 0
        for reminder in claimed:
            if reminder.chat_id != self._settings.allowed_chat_id:
                await self._reminders.mark_canceled_by_worker(
                    reminder.id, reason="Chat is not the configured allowed chat"
                )
                canceled += 1
                continue

            outcome = await self._deliver_single(sender, reminder)
            if outcome == "sent":
                sent += 1
            elif outcome == "canceled":
                canceled += 1
            elif outcome == "retried":
                retried += 1
            else:
                failed += 1

        return WorkerRunStats(
            recovered=recovered,
            claimed=len(claimed),
            sent=sent,
            canceled=canceled,
            retried=retried,
            failed=failed,
        )

    async def _deliver_single(self, sender: MessageSender, reminder: Reminder) -> str:
        now_ts = self._now_ts()
        async with AsyncExitStack() as stack:
            if reminder.task_id is not None:
                await stack.enter_async_context(self._task_service.get_task_lock(reminder.task_id))

            # Recheck current reminder & task state immediately before sending.
            fresh_rem = await self._reminders.get_reminder(reminder.chat_id, reminder.id)
            if fresh_rem is None or fresh_rem.status != reminder.status:
                return "canceled"

            task: Task | None = None
            if reminder.task_id is not None:
                task = await self._tasks.get_task(reminder.chat_id, reminder.task_id)
                if task is None or task.status == TaskStatus.DONE:
                    await self._reminders.mark_canceled_by_worker(
                        reminder.id, reason="Task completed or deleted before delivery"
                    )
                    return "canceled"
                user_ids = {uid for uid in (task.assigned_to, task.created_by) if uid is not None}
            else:
                user_ids = {reminder.created_by} if reminder.created_by is not None else set()

            member_map = await self._members.get_members_by_ids(reminder.chat_id, user_ids)
            creator_id = task.created_by if task is not None else reminder.created_by
            text = format_reminder_notification(
                reminder,
                task,
                assignee=(
                    member_map.get(task.assigned_to)
                    if task is not None and task.assigned_to is not None
                    else None
                ),
                creator=member_map.get(creator_id) if creator_id is not None else None,
                settings=self._settings,
            )

            try:
                msg = await self._send_with_thread_fallback(
                    sender,
                    chat_id=reminder.chat_id,
                    text=text,
                    thread_id=reminder.thread_id,
                )
            except RetryAfter as exc:
                attempts = reminder.attempts + 1
                raw_retry = exc._retry_after if hasattr(exc, "_retry_after") else exc.retry_after
                retry_secs = (
                    raw_retry.total_seconds()
                    if isinstance(raw_retry, timedelta)
                    else float(raw_retry)
                )
                reason = sanitize_secret(f"RetryAfter: {retry_secs:.0f}s", self._settings.bot_token)
                if attempts >= MAX_REMINDER_ATTEMPTS:
                    await self._reminders.mark_failed(
                        reminder.id, attempts=attempts, last_error=reason
                    )
                    logger.error(
                        "Reminder #%d permanently failed after %d attempts (%s)",
                        reminder.id,
                        attempts,
                        reason,
                    )
                    return "failed"
                delay = max(1, math.ceil(retry_secs))
                await self._reminders.mark_retry(
                    reminder.id,
                    attempts=attempts,
                    next_attempt_at_utc=now_ts + delay,
                    last_error=reason,
                )
                return "retried"
            except (TimedOut, NetworkError) as exc:
                attempts = reminder.attempts + 1
                reason = sanitize_secret(f"{type(exc).__name__}: {exc}", self._settings.bot_token)
                if attempts >= MAX_REMINDER_ATTEMPTS:
                    await self._reminders.mark_failed(
                        reminder.id, attempts=attempts, last_error=reason
                    )
                    logger.error(
                        "Reminder #%d permanently failed after %d transient attempts: %s",
                        reminder.id,
                        attempts,
                        reason,
                    )
                    return "failed"
                backoff = min(3600, 30 * (2 ** (attempts - 1)))
                await self._reminders.mark_retry(
                    reminder.id,
                    attempts=attempts,
                    next_attempt_at_utc=now_ts + backoff,
                    last_error=reason,
                )
                return "retried"
            except (Forbidden, BadRequest, TelegramError) as exc:
                attempts = reminder.attempts + 1
                reason = sanitize_secret(f"{type(exc).__name__}: {exc}", self._settings.bot_token)
                await self._reminders.mark_failed(reminder.id, attempts=attempts, last_error=reason)
                logger.error(
                    "Reminder #%d failed with permanent Telegram error: %s",
                    reminder.id,
                    reason,
                )
                return "failed"

            await self._reminders.mark_sent(
                reminder.id,
                sent_at_utc=now_ts,
                sent_message_id=msg.message_id,
            )
            return "sent"

    async def _send_with_thread_fallback(
        self,
        sender: MessageSender,
        *,
        chat_id: int,
        text: str,
        thread_id: int | None,
    ) -> Message:
        preview = LinkPreviewOptions(is_disabled=True)
        try:
            return await sender.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                message_thread_id=thread_id,
                link_preview_options=preview,
            )
        except BadRequest as exc:
            if thread_id is not None and "thread" in str(exc).lower():
                logger.warning(
                    "Topic thread %s unavailable for chat %s; falling back to main chat.",
                    thread_id,
                    chat_id,
                )
                fallback_text = f"{text}\n<i>(Original topic no longer available)</i>"
                return await sender.send_message(
                    chat_id=chat_id,
                    text=fallback_text,
                    parse_mode=ParseMode.HTML,
                    message_thread_id=None,
                    link_preview_options=preview,
                )
            raise

    async def process_daily_digest_if_due(self, sender: MessageSender) -> bool:
        """Send the optional daily summary once per local date when enabled."""
        if not self._settings.enable_daily_digest:
            return False

        now_utc = self._clock()
        now_local = now_utc.astimezone(self._settings.tz)
        digest_hour, digest_minute = (int(p) for p in self._settings.daily_digest_time.split(":"))
        target_local = datetime.combine(
            now_local.date(),
            time(digest_hour, digest_minute),
            tzinfo=self._settings.tz,
        )
        if now_local < target_local:
            return False

        date_key = now_local.date().isoformat()
        chat_id = self._settings.allowed_chat_id
        if await self._reminders.has_digest_sent(chat_id, date_key):
            return False

        day_start = datetime.combine(now_local.date(), time(0, 0), tzinfo=self._settings.tz)
        day_end = day_start + timedelta(days=1)
        since_yesterday = day_start - timedelta(days=1)
        now_ts = to_epoch(now_utc)
        summary = await self._tasks.digest_summary(
            chat_id,
            now_ts=now_ts,
            day_start_utc=to_epoch(day_start),
            day_end_utc=to_epoch(day_end),
            since_utc=to_epoch(since_yesterday),
            top_limit=5,
        )

        stats_lines = [
            f"• Pending: <b>{summary['pending']}</b>",
            f"• Due today: <b>{summary['due_today']}</b>",
            f"• Overdue: <b>{summary['overdue']}</b>",
            f"• Completed (last 24h): <b>{summary['completed_recent']}</b>",
        ]
        top_tasks: list[Task] = summary["top_tasks"]  # type: ignore[assignment]
        if top_tasks:
            stats_lines.append("")
            stats_lines.append("<b>Top open tasks:</b>")
            for t in top_tasks:
                due_part = ""
                if t.due_at_utc is not None:
                    flag = " · ⚠️ Overdue" if t.due_at_utc < now_ts else ""
                    due_fb = html.escape(
                        format_local(t.due_at_utc, self._settings.tz, self._settings.timezone_name)
                    )
                    due_part = (
                        f' — Due <tg-time unix="{int(t.due_at_utc)}" format="wDT">{due_fb}</tg-time>'
                        f"{flag}"
                    )
                stats_lines.append(f"• #{t.id} {html.escape(t.title[:80])}{due_part}")
        else:
            stats_lines.append("")
            stats_lines.append("<i>No pending tasks right now.</i>")

        digest_text = (
            f"<b>Daily Task Digest — {html.escape(date_key)}</b>\n"
            f"Timezone: {html.escape(self._settings.timezone_name)}\n\n"
            f"<blockquote>{chr(10).join(stats_lines)}</blockquote>"
        )

        msg = await sender.send_message(
            chat_id=chat_id,
            text=digest_text,
            parse_mode=ParseMode.HTML,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
        await self._reminders.record_digest_sent(
            chat_id,
            date_key,
            sent_at_utc=now_ts,
            sent_message_id=msg.message_id,
        )
        return True
