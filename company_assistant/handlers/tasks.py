from __future__ import annotations

from telegram import MessageEntity, Update
from telegram.ext import ContextTypes

from company_assistant.auth import extract_display_name, is_valid_human_user
from company_assistant.handlers import (
    extract_command_args,
    get_services,
    guard_command,
    make_member_verifier,
    parse_positive_int,
    reply_html,
)
from company_assistant.services.tasks import TaskError, ValidationError
from company_assistant.time_utils import TimeParseError, to_epoch
from company_assistant.ui import (
    confirm_delete_keyboard,
    esc,
    format_confirm_delete,
    format_member_mention,
    format_task_card,
    format_task_list,
    task_list_keyboard,
    tg_time,
    truncate_plain,
)


async def cmd_task(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)

    direct_text = extract_command_args(msg)
    replied = msg.reply_to_message
    source_message_id = replied.message_id if replied is not None else None

    if direct_text:
        raw_text = direct_text
    elif replied is not None:
        replied_text = (replied.text or replied.caption or "").strip()
        if not replied_text:
            await reply_html(
                msg,
                "⚠️ The replied-to message has no text or caption to turn into a task.\n"
                "Provide task text directly: <code>/task Complete the landing page</code>",
            )
            return
        raw_text = replied_text
    else:
        await reply_html(
            msg,
            "Usage: <code>/task Complete the landing page</code>\n"
            "Or reply to any text message with <code>/task</code>.",
        )
        return

    try:
        task, created = await services.task_service.create_task(
            actor,
            raw_text,
            source_message_id=source_message_id,
            source_thread_id=msg.message_thread_id,
            operation_key=f"upd:{update.update_id}",
        )
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, task.id)
    position = await services.task_service.get_task_position(actor.chat_id, task.id)
    display_num = position if position is not None else task.id
    now_ts = to_epoch(services.clock())
    header = (
        f"✅ <b>Task #{display_num} created</b>"
        if created
        else f"ℹ️ <b>Task #{display_num} already created</b>"
    )
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
    )


async def cmd_removetask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove an active task by its 1-based /tasks list number and shift remaining tasks up."""
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(
            msg,
            "Usage: <code>/removetask &lt;number&gt;</code> (e.g. <code>/removetask 1</code>)",
        )
        return
    try:
        number = parse_positive_int(raw.split()[0], "Task number")
        removed, remaining, canceled = await services.task_service.remove_task_by_number(
            actor, number
        )
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    rem_note = (
        f" ({canceled} pending reminder{'s' if canceled != 1 else ''} canceled)" if canceled else ""
    )
    shift_note = (
        f"Remaining tasks shifted up ({remaining} left). Use <code>/tasks</code> to view."
        if remaining > 0
        else "The active task list is now empty."
    )
    await reply_html(
        msg,
        f"✅ <b>Removed task #{number}:</b> {esc(removed.title)}{rem_note}\n{shift_note}",
    )


async def cmd_cleartasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Move all active tasks the actor may complete into /archive."""
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    try:
        cleared, canceled, skipped = await services.task_service.clear_active_tasks(actor)
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    if not cleared:
        await reply_html(
            msg, "<b>Active Tasks</b>\n\n<blockquote>No active tasks to clear.</blockquote>"
        )
        return

    count = len(cleared)
    word = "task" if count == 1 else "tasks"
    rem_note = (
        f" ({canceled} pending reminder{'s' if canceled != 1 else ''} canceled)" if canceled else ""
    )
    items_html = "\n".join(f"• {esc(truncate_plain(t.title, 65))}" for t in cleared)
    if len(items_html) > 3400:
        # Keep Telegram's HTML payload safely bounded if many tasks are cleared at once.
        lines: list[str] = []
        used = 0
        for t in cleared:
            ln = f"• {esc(truncate_plain(t.title, 65))}"
            if used + len(ln) + 1 > 3300:
                lines.append("<i>… (more tasks archived)</i>")
                break
            lines.append(ln)
            used += len(ln) + 1
        items_html = "\n".join(lines)

    footer_parts = ["Use /archive to view completed tasks (or /reopen &lt;id&gt; to restore)."]
    if skipped:
        footer_parts.append(
            f"{skipped} task{'s' if skipped != 1 else ''} skipped (creator, assignee, or admin only)."
        )
    await reply_html(
        msg,
        f"✅ <b>Cleared {count} {word} → /archive</b>{rem_note}\n\n"
        f"<blockquote>{items_html}</blockquote>\n\n"
        f"<i>{' '.join(footer_parts)}</i>",
    )


async def _send_task_board(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    kind: str,
    title: str,
    empty_message: str,
    pending_only: bool = False,
    completed_only: bool = False,
    mine_only: bool = False,
) -> None:
    actor = await guard_command(update, context)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw_args = extract_command_args(msg)
    try:
        page = parse_positive_int(raw_args, "Page number") if raw_args else 1
        result = await services.task_service.list_board(
            actor.chat_id,
            page=page,
            pending_only=pending_only,
            completed_only=completed_only,
            assigned_to=actor.user_id if mine_only else None,
        )
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}\nUsage: <code>/{kind} [page]</code>")
        return

    now_ts = to_epoch(services.clock())
    text = format_task_list(
        title, result, services.settings, now_ts, empty_message=empty_message, kind=kind
    )
    kb = task_list_keyboard(kind, result, actor.user_id)
    await reply_html(msg, text, reply_markup=kb)


async def cmd_tasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_task_board(
        update,
        context,
        kind="tasks",
        title="Active Tasks",
        empty_message="No active tasks. Add one with /todo <description> (completed tasks are in /archive).",
        pending_only=True,
    )


async def cmd_archive(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_task_board(
        update,
        context,
        kind="archive",
        title="Task Archive",
        empty_message="No completed tasks in archive yet. Use /done <id> to archive a finished task.",
        completed_only=True,
    )


async def cmd_pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_task_board(
        update,
        context,
        kind="pending",
        title="Pending Tasks",
        empty_message="All caught up — no open or in-progress tasks.",
        pending_only=True,
    )


async def cmd_mytasks(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await _send_task_board(
        update,
        context,
        kind="mytasks",
        title="Your Assigned Tasks",
        empty_message="You have no tasks assigned to you right now.",
        mine_only=True,
    )


async def cmd_assign(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    tokens = raw.split()
    if not tokens:
        await reply_html(
            msg,
            "Usage: <code>/assign &lt;task_id&gt; &lt;@username|user_id&gt;</code>\n"
            "Or reply to a member's message with <code>/assign &lt;task_id&gt;</code>.",
        )
        return

    try:
        task_num = parse_positive_int(tokens[0], "Task number")
    except ValidationError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    verifier = make_member_verifier(context)

    # Check Telegram TEXT_MENTION entity first (provides numeric User ID even without @username).
    text_mention_user = None
    for entity in msg.entities or ():
        if entity.type == MessageEntity.TEXT_MENTION and entity.user is not None:
            text_mention_user = entity.user
            break

    try:
        if text_mention_user is not None:
            if not is_valid_human_user(text_mention_user):
                raise ValidationError("Tasks cannot be assigned to bots or anonymous accounts.")
            target_member = await services.task_service.verify_and_upsert_member(
                chat_id=actor.chat_id,
                user_id=text_mention_user.id,
                username=text_mention_user.username,
                display_name=extract_display_name(text_mention_user),
                verify_member_fn=verifier,
            )
        elif len(tokens) >= 2:
            target_member = await services.task_service.resolve_member_by_token(
                actor.chat_id,
                tokens[1],
                verify_member_fn=verifier,
            )
        elif msg.reply_to_message is not None:
            replied = msg.reply_to_message
            if replied.sender_chat is not None or not is_valid_human_user(replied.from_user):
                raise ValidationError(
                    "Cannot assign to a bot or anonymous channel/admin message. "
                    "Reply to a regular human member's message or use their numeric ID."
                )
            assert replied.from_user is not None
            target_member = await services.task_service.verify_and_upsert_member(
                chat_id=actor.chat_id,
                user_id=replied.from_user.id,
                username=replied.from_user.username,
                display_name=extract_display_name(replied.from_user),
                verify_member_fn=verifier,
            )
        else:
            raise ValidationError(
                "Specify who to assign: /assign 1 @alex, /assign 1 123456789, "
                "or reply to a member's message with /assign 1."
            )

        target_task = await services.task_service.resolve_active_task(actor.chat_id, task_num)
        updated, changed = await services.task_service.assign_task(
            actor,
            target_task.id,
            target_member,
            operation_key=f"upd:{update.update_id}",
        )
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    now_ts = to_epoch(services.clock())
    mention = format_member_mention(target_member, target_member.user_id)
    header = (
        f"✅ <b>Task #{task_num} assigned to {mention}</b>"
        if changed
        else f"ℹ️ <b>Task #{task_num} is already assigned to {mention}</b>"
    )
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
    )


async def cmd_inprogress(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(msg, "Usage: <code>/inprogress &lt;number&gt;</code>")
        return
    try:
        task_num = parse_positive_int(raw.split()[0], "Task number")
        target_task = await services.task_service.resolve_active_task(actor.chat_id, task_num)
        updated, changed = await services.task_service.start_task(actor, target_task.id)
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    now_ts = to_epoch(services.clock())
    header = (
        f"⏳ <b>Task #{task_num} marked In Progress</b>"
        if changed
        else f"ℹ️ <b>Task #{task_num} is already In Progress</b>"
    )
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
    )


async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(msg, "Usage: <code>/done &lt;number&gt;</code>")
        return
    try:
        task_num = parse_positive_int(raw.split()[0], "Task number")
        target_task = await services.task_service.resolve_active_task(actor.chat_id, task_num)
        updated, changed, canceled = await services.task_service.complete_task(
            actor, target_task.id
        )
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    now_ts = to_epoch(services.clock())
    if changed:
        rem_note = (
            f" ({canceled} pending reminder{'s' if canceled != 1 else ''} canceled)"
            if canceled
            else ""
        )
        header = f"✅ <b>Task #{task_num} completed &amp; moved to /archive</b>{rem_note}"
    else:
        header = f"ℹ️ <b>Task #{task_num} was already completed (in /archive)</b>"
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
    )


async def cmd_reopen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(msg, "Usage: <code>/reopen &lt;task_id&gt;</code>")
        return
    try:
        task_id = parse_positive_int(raw.split()[0], "Task ID")
        updated, changed = await services.task_service.reopen_task(actor, task_id)
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    position = await services.task_service.get_task_position(actor.chat_id, updated.id)
    display_num = position if position is not None else updated.id
    now_ts = to_epoch(services.clock())
    header = (
        f"○ <b>Task #{display_num} reopened</b> (canceled reminders are not recreated automatically)"
        if changed
        else f"ℹ️ <b>Task #{display_num} is already open</b>"
    )
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
    )


async def cmd_deadline(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
            "Usage: <code>/deadline &lt;number&gt; YYYY-MM-DD [HH:MM]</code>\n"
            "Example: <code>/deadline 1 2026-12-20 18:00</code> (date alone defaults to 23:59).",
        )
        return
    try:
        task_num = parse_positive_int(parts[0], "Task number")
        target_task = await services.task_service.resolve_active_task(actor.chat_id, task_num)
        updated, is_past = await services.task_service.set_deadline(actor, target_task.id, parts[1])
    except (TaskError, TimeParseError) as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    now_ts = to_epoch(services.clock())
    due_html = tg_time(updated.due_at_utc or now_ts, services.settings)
    overdue_flag = " — ⚠️ <b>already overdue</b>" if is_past else ""
    header = f"✅ <b>Deadline set for Task #{task_num}:</b> {due_html}{overdue_flag}"
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
    )


async def cmd_edit(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    parts = raw.split(maxsplit=1)
    if len(parts) < 2:
        await reply_html(msg, "Usage: <code>/edit &lt;number&gt; &lt;updated task text&gt;</code>")
        return
    try:
        task_num = parse_positive_int(parts[0], "Task number")
        target_task = await services.task_service.resolve_active_task(actor.chat_id, task_num)
        updated = await services.task_service.edit_task(actor, target_task.id, parts[1])
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    now_ts = to_epoch(services.clock())
    await reply_html(
        msg,
        format_task_card(
            details, services.settings, now_ts, header=f"✅ <b>Task #{task_num} updated</b>"
        ),
    )


async def cmd_priority(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    parts = extract_command_args(msg).split()
    if len(parts) < 2:
        await reply_html(
            msg, "Usage: <code>/priority &lt;number&gt; &lt;low|normal|high&gt;</code>"
        )
        return
    try:
        task_num = parse_positive_int(parts[0], "Task number")
        target_task = await services.task_service.resolve_active_task(actor.chat_id, task_num)
        updated, changed = await services.task_service.set_priority(actor, target_task.id, parts[1])
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    now_ts = to_epoch(services.clock())
    header = (
        f"✅ <b>Task #{task_num} priority set to {updated.priority.value.title()}</b>"
        if changed
        else f"ℹ️ <b>Task #{task_num} priority is already {updated.priority.value.title()}</b>"
    )
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
    )


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(msg, "Usage: <code>/delete &lt;number&gt;</code>")
        return
    try:
        task_num = parse_positive_int(raw.split()[0], "Task number")
        target_task = await services.task_service.resolve_active_task(actor.chat_id, task_num)
        task, pending = await services.task_service.request_delete(actor, target_task.id)
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    text = format_confirm_delete(
        "Task",
        task_num,
        task.title,
        actor.display_name,
        extra_note="Pending reminders for this task will also be canceled.",
    )
    await reply_html(
        msg,
        text,
        reply_markup=confirm_delete_keyboard(pending.token, confirm_label="Delete task"),
    )
