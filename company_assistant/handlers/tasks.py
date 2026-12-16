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
from company_assistant.time_utils import TimeParseError, format_local, to_epoch
from company_assistant.ui import (
    confirm_delete_keyboard,
    esc,
    format_member_mention,
    format_task_card,
    format_task_list,
    task_card_keyboard,
    task_list_keyboard,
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
    now_ts = to_epoch(services.clock())
    header = (
        f"✅ <b>Task #{task.id} created</b>"
        if created
        else f"ℹ️ <b>Task #{task.id} already created</b>"
    )
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
        reply_markup=task_card_keyboard(task),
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
    text = format_task_list(title, result, services.settings, now_ts, empty_message=empty_message)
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
        title="Completed Tasks (Archive)",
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
        task_id = parse_positive_int(tokens[0], "Task ID")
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

        updated, changed = await services.task_service.assign_task(
            actor,
            task_id,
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
        f"👤 <b>Task #{updated.id} assigned to {mention}</b>"
        if changed
        else f"ℹ️ <b>Task #{updated.id} is already assigned to {mention}</b>"
    )
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
        reply_markup=task_card_keyboard(updated),
    )


async def cmd_inprogress(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(msg, "Usage: <code>/inprogress &lt;task_id&gt;</code>")
        return
    try:
        task_id = parse_positive_int(raw.split()[0], "Task ID")
        updated, changed = await services.task_service.start_task(actor, task_id)
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    now_ts = to_epoch(services.clock())
    header = (
        f"🟨 <b>Task #{updated.id} marked In Progress</b>"
        if changed
        else f"ℹ️ <b>Task #{updated.id} is already In Progress</b>"
    )
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
        reply_markup=task_card_keyboard(updated),
    )


async def cmd_done(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(msg, "Usage: <code>/done &lt;task_id&gt;</code>")
        return
    try:
        task_id = parse_positive_int(raw.split()[0], "Task ID")
        updated, changed, canceled = await services.task_service.complete_task(actor, task_id)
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
        header = f"✅ <b>Task #{updated.id} completed &amp; moved to /archive</b>{rem_note}"
    else:
        header = f"ℹ️ <b>Task #{updated.id} was already completed (in /archive)</b>"
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
        reply_markup=task_card_keyboard(updated),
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
    now_ts = to_epoch(services.clock())
    header = (
        f"↩ <b>Task #{updated.id} reopened</b> (canceled reminders are not recreated automatically)"
        if changed
        else f"ℹ️ <b>Task #{updated.id} is already open</b>"
    )
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
        reply_markup=task_card_keyboard(updated),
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
            "Usage: <code>/deadline &lt;task_id&gt; YYYY-MM-DD [HH:MM]</code>\n"
            "Example: <code>/deadline 1 2026-12-20 18:00</code> (date alone defaults to 23:59).",
        )
        return
    try:
        task_id = parse_positive_int(parts[0], "Task ID")
        updated, is_past = await services.task_service.set_deadline(actor, task_id, parts[1])
    except (TaskError, TimeParseError) as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    now_ts = to_epoch(services.clock())
    due_str = format_local(
        updated.due_at_utc or now_ts, services.settings.tz, services.settings.timezone_name
    )
    overdue_flag = " — ⚠️ <b>already overdue</b>" if is_past else ""
    header = f"📅 <b>Deadline set for Task #{updated.id}:</b> {esc(due_str)}{overdue_flag}"
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
        reply_markup=task_card_keyboard(updated),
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
        await reply_html(msg, "Usage: <code>/edit &lt;task_id&gt; &lt;updated task text&gt;</code>")
        return
    try:
        task_id = parse_positive_int(parts[0], "Task ID")
        updated = await services.task_service.edit_task(actor, task_id, parts[1])
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    now_ts = to_epoch(services.clock())
    await reply_html(
        msg,
        format_task_card(
            details, services.settings, now_ts, header=f"✏️ <b>Task #{updated.id} updated</b>"
        ),
        reply_markup=task_card_keyboard(updated),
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
            msg, "Usage: <code>/priority &lt;task_id&gt; &lt;low|normal|high&gt;</code>"
        )
        return
    try:
        task_id = parse_positive_int(parts[0], "Task ID")
        updated, changed = await services.task_service.set_priority(actor, task_id, parts[1])
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    now_ts = to_epoch(services.clock())
    header = (
        f"🏷 <b>Task #{updated.id} priority set to {updated.priority.value.title()}</b>"
        if changed
        else f"ℹ️ <b>Task #{updated.id} priority is already {updated.priority.value.title()}</b>"
    )
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
        reply_markup=task_card_keyboard(updated),
    )


async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(msg, "Usage: <code>/delete &lt;task_id&gt;</code>")
        return
    try:
        task_id = parse_positive_int(raw.split()[0], "Task ID")
        task, pending = await services.task_service.request_delete(actor, task_id)
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    text = (
        f"🗑 <b>Confirm deletion of Task #{task.id}</b>\n"
        f"{esc(task.title)}\n\n"
        f"Pending reminders for this task will also be canceled. "
        f"Only <b>{esc(actor.display_name)}</b> can confirm (expires in 5 minutes)."
    )
    await reply_html(msg, text, reply_markup=confirm_delete_keyboard(pending.token))
