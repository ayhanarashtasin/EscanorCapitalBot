from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from company_assistant.handlers import (
    extract_command_args,
    get_services,
    guard_command,
    parse_positive_int,
    reply_html,
)
from company_assistant.services.tasks import TaskError, ValidationError
from company_assistant.time_utils import TimeParseError, format_local
from company_assistant.ui import (
    esc,
    format_reminders_list,
    reminders_list_keyboard,
)


async def cmd_remind(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    parts = raw.split(maxsplit=1)
    if len(parts) < 2:
        await reply_html(
            msg,
            "Usage: <code>/remind &lt;task_id&gt; &lt;YYYY-MM-DD HH:MM | HH:MM | in 30m&gt;</code>\n"
            "Examples:\n"
            "• <code>/remind 1 2026-12-20 17:00</code>\n"
            "• <code>/remind 1 18:00</code>\n"
            "• <code>/remind 1 in 30m</code>",
        )
        return

    try:
        task_id = parse_positive_int(parts[0], "Task ID")
        reminder, task, created = await services.reminder_service.schedule_reminder(
            actor,
            task_id,
            parts[1],
            operation_key=f"upd:{update.update_id}",
        )
    except (TaskError, TimeParseError) as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    when_str = format_local(
        reminder.due_at_utc,
        services.settings.tz,
        services.settings.timezone_name,
    )
    heading = (
        f"🔔 <b>Reminder #{reminder.id} scheduled</b>"
        if created
        else f"ℹ️ <b>Reminder #{reminder.id} already scheduled</b>"
    )
    text = "\n".join(
        [
            heading,
            f"Task: <b>#{task.id}</b> — {esc(task.title)}",
            f"When: <b>{esc(when_str)}</b>",
            f"Cancel anytime with <code>/cancelreminder {reminder.id}</code>.",
        ]
    )
    await reply_html(msg, text)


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
        await reply_html(
            msg,
            f"✖ <b>Reminder #{reminder.id}</b> for Task #{reminder.task_id} has been canceled.",
        )
    else:
        await reply_html(
            msg,
            f"ℹ️ Reminder #{reminder.id} is already <b>{esc(reminder.status.value)}</b>.",
        )
