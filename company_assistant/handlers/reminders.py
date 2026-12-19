from __future__ import annotations

from telegram import Message, Update
from telegram.ext import ContextTypes

from company_assistant.handlers import (
    extract_command_args,
    get_services,
    guard_command,
    parse_positive_int,
    reply_html,
)
from company_assistant.services.tasks import TaskError, ValidationError
from company_assistant.time_utils import TimeParseError, split_quick_reminder_args
from company_assistant.ui import (
    esc,
    format_reminders_list,
    reminders_list_keyboard,
    tg_time,
    truncate_plain,
)

_QUICK_USAGE_HTML = (
    "🕒 Please provide the time and message for the reminder.\n"
    "<b>Usage:</b> <code>/remindme 1h30m &lt;message&gt;</code> "
    "(or <code>/remind 1h30m &lt;message&gt;</code>)\n"
    "<b>Supported:</b> <code>d</code>, <code>h</code>, <code>m</code> "
    "(e.g. <code>45m</code>, <code>2h</code>, <code>1d</code>, <code>1h30m</code>, <code>2d4h</code>) · "
    "<i>Also accepts HH:MM or replying to a message</i>"
)

_COMBINED_USAGE_HTML = (
    f"{_QUICK_USAGE_HTML}\n"
    "<b>Task reminder:</b> <code>/remind &lt;task_id&gt; &lt;1h30m | HH:MM | YYYY-MM-DD HH:MM&gt;</code>"
)


async def _handle_quick_reminder(
    msg: Message,
    actor,
    services,
    raw: str,
    *,
    operation_key: str,
) -> None:
    parsed = split_quick_reminder_args(raw)
    if parsed is None:
        await reply_html(msg, _QUICK_USAGE_HTML)
        return

    raw_when, note = parsed
    if not note and msg.reply_to_message is not None:
        note = (msg.reply_to_message.text or msg.reply_to_message.caption or "").strip()

    if not note:
        await reply_html(msg, _QUICK_USAGE_HTML)
        return

    try:
        reminder, created = await services.reminder_service.schedule_quick_reminder(
            actor,
            raw_when,
            note,
            operation_key=operation_key,
        )
    except (TaskError, TimeParseError) as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    when_html = tg_time(reminder.due_at_utc, services.settings)
    heading = (
        f"✅ <b>Reminder #{reminder.id} scheduled</b>"
        if created
        else f"ℹ️ <b>Reminder #{reminder.id} already scheduled</b>"
    )
    text = (
        f"{heading}\n\n"
        f"<blockquote><b>{esc(truncate_plain(reminder.note or note, 160))}</b>\n"
        f"When: {when_html}</blockquote>\n\n"
        f"<i>Cancel anytime with /cancelreminder {reminder.id}</i>"
    )
    await reply_html(msg, text)


async def cmd_remindme(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(msg, _QUICK_USAGE_HTML)
        return
    await _handle_quick_reminder(msg, actor, services, raw, operation_key=f"upd:{update.update_id}")


async def cmd_remind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    parts = raw.split(maxsplit=1)
    if not parts:
        await reply_html(msg, _COMBINED_USAGE_HTML)
        return

    # Plain numeric (or signed numeric) leading token selects task-linked mode;
    # duration/clock/date leading tokens (1h30m, 2d4h, 45m, 1d, 18:00) use quick mode.
    first = parts[0]
    if first.lstrip("+-").isdigit():
        if len(parts) < 2:
            await reply_html(msg, _COMBINED_USAGE_HTML)
            return
        try:
            task_num = parse_positive_int(first, "Task number")
            target_task = await services.task_service.resolve_active_task(actor.chat_id, task_num)
            reminder, task, created = await services.reminder_service.schedule_reminder(
                actor,
                target_task.id,
                parts[1],
                operation_key=f"upd:{update.update_id}",
            )
        except (TaskError, TimeParseError) as exc:
            await reply_html(msg, f"⚠️ {esc(str(exc))}")
            return

        when_html = tg_time(reminder.due_at_utc, services.settings)
        heading = (
            f"✅ <b>Reminder #{reminder.id} scheduled</b>"
            if created
            else f"ℹ️ <b>Reminder #{reminder.id} already scheduled</b>"
        )
        text = (
            f"{heading}\n\n"
            f"<blockquote>Task #{task_num}: <b>{esc(truncate_plain(task.title, 70))}</b>\n"
            f"When: {when_html}</blockquote>\n\n"
            f"<i>Cancel anytime with /cancelreminder {reminder.id}</i>"
        )
        await reply_html(msg, text)
        return

    await _handle_quick_reminder(msg, actor, services, raw, operation_key=f"upd:{update.update_id}")


async def cmd_reminders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    try:
        page = parse_positive_int(raw, "Page number") if raw else 1
        result = await services.reminder_service.list_upcoming(actor, page=page)
    except ValidationError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}\nUsage: <code>/reminders [page]</code>")
        return

    text = format_reminders_list(result, services.settings, is_admin_view=actor.is_admin)
    kb = reminders_list_keyboard(result, actor.user_id)
    await reply_html(msg, text, reply_markup=kb)


async def cmd_cancelreminder(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(msg, "Usage: <code>/cancelreminder &lt;reminder_id&gt;</code>")
        return
    try:
        reminder_id = parse_positive_int(raw.split()[0], "Reminder ID")
        reminder, changed = await services.reminder_service.cancel_reminder(actor, reminder_id)
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    if changed:
        detail = (
            f"Task #{reminder.task_id}"
            if reminder.task_id is not None
            else esc(truncate_plain(reminder.note or "Standalone reminder", 70))
        )
        await reply_html(
            msg,
            f"✅ <b>Reminder #{reminder.id} canceled</b>\n<blockquote>{detail}</blockquote>",
        )
    else:
        await reply_html(
            msg,
            f"ℹ️ Reminder #{reminder.id} is already <b>{esc(reminder.status.value)}</b>.",
        )
