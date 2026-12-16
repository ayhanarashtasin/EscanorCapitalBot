from __future__ import annotations

from telegram import CallbackQuery, LinkPreviewOptions, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import ContextTypes

from company_assistant.auth import (
    AuthorizedActor,
    authorize_update,
    can_manage_task,
)
from company_assistant.handlers import (
    GROUP_WRITE_LIMIT_PER_MIN,
    USER_WRITE_LIMIT_PER_MIN,
    AppServices,
    get_services,
    make_member_verifier,
)
from company_assistant.services.tasks import CONFIRMATION_TTL_SECONDS, TaskError
from company_assistant.time_utils import to_epoch
from company_assistant.ui import (
    MAX_CALLBACK_BYTES,
    assign_picker_keyboard,
    confirm_delete_keyboard,
    esc,
    format_confirm_delete,
    format_links_list,
    format_member_mention,
    format_members_list,
    format_reminders_list,
    format_search_results,
    format_task_card,
    format_task_list,
    links_list_keyboard,
    members_list_keyboard,
    reminders_list_keyboard,
    search_results_keyboard,
    task_card_keyboard,
    task_list_keyboard,
    truncate_plain,
)

_PRIORITY_CODES = {"L": "low", "N": "normal", "H": "high"}


async def _safe_edit(query: CallbackQuery, text: str, *, reply_markup=None) -> None:
    try:
        await query.edit_message_text(
            text=text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


def _parse_int(raw: str) -> int | None:
    try:
        val = int(raw)
        return val if val >= 1 else None
    except ValueError:
        return None


def _check_write_rate(services: AppServices, actor: AuthorizedActor) -> bool:
    u_ok = services.rate_limiter.allow(
        "write_user", actor.user_id, limit=USER_WRITE_LIMIT_PER_MIN, window_seconds=60
    )
    g_ok = services.rate_limiter.allow(
        "write_group", actor.chat_id, limit=GROUP_WRITE_LIMIT_PER_MIN, window_seconds=60
    )
    return u_ok and g_ok


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return

    services = get_services(context)
    actor, _ = authorize_update(update, services.settings)
    if actor is None:
        await query.answer("Not authorized.", show_alert=False)
        return

    raw_data = query.data or ""
    raw_bytes = raw_data.encode("utf-8")
    if not (1 <= len(raw_bytes) <= MAX_CALLBACK_BYTES):
        await query.answer("Invalid action payload.", show_alert=False)
        return

    if raw_data == "noop":
        await query.answer()
        return

    now_ts = to_epoch(services.clock())
    await services.members_repo.upsert_member(
        chat_id=actor.chat_id,
        user_id=actor.user_id,
        username=actor.username,
        display_name=actor.display_name,
        now_ts=now_ts,
    )

    parts = raw_data.split(":")
    try:
        prefix = parts[0]
        if prefix == "t":
            await _handle_task_callback(query, context, services, actor, parts, now_ts)
        elif prefix == "l":
            await _handle_link_callback(query, services, actor, parts)
        elif prefix == "pg":
            await _handle_pagination_callback(query, services, actor, parts, now_ts)
        elif prefix == "sp":
            await _handle_search_page_callback(query, services, actor, parts, now_ts)
        elif prefix == "cf":
            await _handle_confirm_callback(query, services, actor, parts, now_ts)
        else:
            await query.answer("Unknown or expired button action.", show_alert=False)
    except TaskError as exc:
        await query.answer(str(exc)[:190], show_alert=True)


async def _handle_task_callback(
    query: CallbackQuery,
    context: ContextTypes.DEFAULT_TYPE,
    services: AppServices,
    actor: AuthorizedActor,
    parts: list[str],
    now_ts: int,
) -> None:
    if len(parts) < 3:
        await query.answer("Invalid task action.", show_alert=False)
        return
    op = parts[1]
    task_id = _parse_int(parts[2])
    if task_id is None:
        await query.answer("Invalid task ID.", show_alert=False)
        return

    if op == "v":
        details = await services.task_service.get_task_details(actor.chat_id, task_id)
        await query.answer()
        await _safe_edit(
            query,
            format_task_card(details, services.settings, now_ts, include_description=True),
            reply_markup=task_card_keyboard(details.task, expanded=True),
        )
        return

    if op in ("s", "d", "r", "as", "p", "del") and not _check_write_rate(services, actor):
        await query.answer("Rate limit reached. Try again shortly.", show_alert=True)
        return

    if op == "s":
        updated, changed = await services.task_service.start_task(actor, task_id)
        details = await services.task_service.get_task_details(actor.chat_id, updated.id)
        await query.answer("Marked In Progress" if changed else "Already In Progress")
        await _safe_edit(
            query,
            format_task_card(details, services.settings, now_ts, include_description=True),
            reply_markup=task_card_keyboard(updated, expanded=True),
        )
        return

    if op == "d":
        updated, changed, canceled = await services.task_service.complete_task(actor, task_id)
        details = await services.task_service.get_task_details(actor.chat_id, updated.id)
        note = "Task completed" if changed else "Already completed"
        if changed and canceled:
            note += f" ({canceled} reminder{'s' if canceled != 1 else ''} canceled)"
        await query.answer(note)
        await _safe_edit(
            query,
            format_task_card(details, services.settings, now_ts, include_description=True),
            reply_markup=task_card_keyboard(updated, expanded=True),
        )
        return

    if op == "r":
        updated, changed = await services.task_service.reopen_task(actor, task_id)
        details = await services.task_service.get_task_details(actor.chat_id, updated.id)
        await query.answer("Task reopened" if changed else "Already open")
        await _safe_edit(
            query,
            format_task_card(details, services.settings, now_ts, include_description=True),
            reply_markup=task_card_keyboard(updated, expanded=True),
        )
        return

    if op == "a":
        page = _parse_int(parts[3]) if len(parts) >= 4 else 1
        if page is None:
            await query.answer("Invalid page.", show_alert=False)
            return
        details = await services.task_service.get_task_details(actor.chat_id, task_id)
        if not can_manage_task(actor.user_id, details.task, services.settings):
            await query.answer(
                "Only the task creator or an admin can assign this task.", show_alert=True
            )
            return
        page_size = services.settings.page_size
        members, total = await services.members_repo.list_members(
            actor.chat_id, limit=page_size, offset=(page - 1) * page_size
        )
        total_pages = max(1, (total + page_size - 1) // page_size)
        if page > total_pages and total > 0:
            page = total_pages
            members, total = await services.members_repo.list_members(
                actor.chat_id, limit=page_size, offset=(page - 1) * page_size
            )
        await query.answer()
        text = (
            f"<b>Assign Task #{task_id}</b>\n"
            f"{esc(truncate_plain(details.task.title, 70))}\n\n"
            "Select a member below, or reply to their message with "
            f"<code>/assign {task_id}</code>.\n"
            "<i>Missing someone? Ask them to run /whoami once.</i>"
        )
        await _safe_edit(
            query,
            text,
            reply_markup=assign_picker_keyboard(task_id, members, page, total_pages),
        )
        return

    if op == "as":
        if len(parts) < 4:
            await query.answer("Invalid assignee.", show_alert=False)
            return
        target_uid = _parse_int(parts[3])
        if target_uid is None:
            await query.answer("Invalid assignee ID.", show_alert=False)
            return
        verifier = make_member_verifier(context)
        member = await services.task_service.resolve_member_by_token(
            actor.chat_id, str(target_uid), verify_member_fn=verifier
        )
        updated, changed = await services.task_service.assign_task(actor, task_id, member)
        details = await services.task_service.get_task_details(actor.chat_id, updated.id)
        await query.answer(f"Assigned to {member.display_name}" if changed else "Already assigned")
        mention = format_member_mention(member, member.user_id)
        header = (
            f"✅ <b>Task #{updated.id} assigned to {mention}</b>"
            if changed
            else f"ℹ️ <b>Task #{updated.id} is already assigned to {mention}</b>"
        )
        await _safe_edit(
            query,
            format_task_card(
                details, services.settings, now_ts, header=header, include_description=True
            ),
            reply_markup=task_card_keyboard(updated, expanded=True),
        )
        return

    if op == "dl":
        details = await services.task_service.get_task_details(actor.chat_id, task_id)
        if not can_manage_task(actor.user_id, details.task, services.settings):
            await query.answer(
                "Only the task creator or an admin can set the deadline.", show_alert=True
            )
            return
        await query.answer()
        if query.message is not None:
            prompt_msg = await context.bot.send_message(
                chat_id=actor.chat_id,
                message_thread_id=actor.thread_id,
                text=(
                    f"<b>Set deadline for Task #{task_id}</b>\n\n"
                    f"Reply to this message with <code>YYYY-MM-DD</code> or <code>YYYY-MM-DD HH:MM</code>, "
                    f"or send <code>/deadline {task_id} YYYY-MM-DD [HH:MM]</code>.\n"
                    f"<i>Timezone: {esc(services.settings.timezone_name)} · expires in 5 min</i>"
                ),
                parse_mode=ParseMode.HTML,
                link_preview_options=LinkPreviewOptions(is_disabled=True),
            )
            await services.db.create_pending_action(
                chat_id=actor.chat_id,
                actor_user_id=actor.user_id,
                action_type="prompt_deadline",
                target_id=task_id,
                payload=str(prompt_msg.message_id),
                now_ts=now_ts,
                ttl_seconds=CONFIRMATION_TTL_SECONDS,
            )
        return

    if op == "p":
        if len(parts) < 4 or parts[3] not in _PRIORITY_CODES:
            await query.answer("Invalid priority.", show_alert=False)
            return
        updated, changed = await services.task_service.set_priority(
            actor, task_id, _PRIORITY_CODES[parts[3]]
        )
        details = await services.task_service.get_task_details(actor.chat_id, updated.id)
        await query.answer(
            f"Priority: {updated.priority.value.title()}" if changed else "Priority unchanged"
        )
        await _safe_edit(
            query,
            format_task_card(details, services.settings, now_ts, include_description=True),
            reply_markup=task_card_keyboard(updated, expanded=True),
        )
        return

    if op == "del":
        task, pending = await services.task_service.request_delete(actor, task_id)
        await query.answer("Please confirm deletion below.")
        text = format_confirm_delete(
            "Task",
            task.id,
            task.title,
            actor.display_name,
            extra_note="Pending reminders for this task will also be canceled.",
        )
        await _safe_edit(
            query,
            text,
            reply_markup=confirm_delete_keyboard(pending.token, confirm_label="Delete task"),
        )
        return

    await query.answer("Unknown task action.", show_alert=False)


async def _handle_link_callback(
    query: CallbackQuery,
    services: AppServices,
    actor: AuthorizedActor,
    parts: list[str],
) -> None:
    if len(parts) != 3 or parts[1] != "del":
        await query.answer("Invalid link action.", show_alert=False)
        return
    link_id = _parse_int(parts[2])
    if link_id is None:
        await query.answer("Invalid link ID.", show_alert=False)
        return
    if not _check_write_rate(services, actor):
        await query.answer("Rate limit reached. Try again shortly.", show_alert=True)
        return

    link, pending = await services.link_service.request_delete(actor, link_id)
    await query.answer("Please confirm link deletion below.")
    text = format_confirm_delete("Link", link.id, link.title, actor.display_name)
    await _safe_edit(
        query,
        text,
        reply_markup=confirm_delete_keyboard(pending.token, confirm_label="Delete link"),
    )


async def _handle_pagination_callback(
    query: CallbackQuery,
    services: AppServices,
    actor: AuthorizedActor,
    parts: list[str],
    now_ts: int,
) -> None:
    if len(parts) != 4:
        await query.answer("Invalid pagination payload.", show_alert=False)
        return
    kind = parts[1]
    page = _parse_int(parts[2])
    owner_id = _parse_int(parts[3])
    if page is None or owner_id is None:
        await query.answer("Invalid page request.", show_alert=False)
        return

    # Personal / role-filtered lists are bound to the initiating actor.
    if kind in ("mytasks", "reminders") and actor.user_id != owner_id:
        await query.answer(
            f"This list belongs to another user. Run /{kind} to view your own.",
            show_alert=True,
        )
        return

    if kind == "tasks":
        res = await services.task_service.list_board(actor.chat_id, page=page, pending_only=True)
        await query.answer()
        await _safe_edit(
            query,
            format_task_list(
                "Active Tasks",
                res,
                services.settings,
                now_ts,
                empty_message="No active tasks (completed tasks are in /archive).",
            ),
            reply_markup=task_list_keyboard("tasks", res, owner_id),
        )
    elif kind == "archive":
        res = await services.task_service.list_board(actor.chat_id, page=page, completed_only=True)
        await query.answer()
        await _safe_edit(
            query,
            format_task_list(
                "Task Archive",
                res,
                services.settings,
                now_ts,
                empty_message="No completed tasks in archive yet.",
                kind="archive",
            ),
            reply_markup=task_list_keyboard("archive", res, owner_id),
        )
    elif kind == "pending":
        res = await services.task_service.list_board(actor.chat_id, page=page, pending_only=True)
        await query.answer()
        await _safe_edit(
            query,
            format_task_list(
                "Pending Tasks", res, services.settings, now_ts, empty_message="No pending tasks."
            ),
            reply_markup=task_list_keyboard("pending", res, owner_id),
        )
    elif kind == "mytasks":
        res = await services.task_service.list_board(
            actor.chat_id, page=page, assigned_to=actor.user_id
        )
        await query.answer()
        await _safe_edit(
            query,
            format_task_list(
                "Your Assigned Tasks",
                res,
                services.settings,
                now_ts,
                empty_message="You have no tasks assigned.",
            ),
            reply_markup=task_list_keyboard("mytasks", res, actor.user_id),
        )
    elif kind == "links":
        res = await services.link_service.list_links(actor.chat_id, page=page)
        await query.answer()
        await _safe_edit(
            query,
            format_links_list(res),
            reply_markup=links_list_keyboard(res, owner_id),
        )
    elif kind == "members":
        page_size = services.settings.page_size
        members, total = await services.members_repo.list_members(
            actor.chat_id, limit=page_size, offset=(page - 1) * page_size
        )
        total_pages = max(1, (total + page_size - 1) // page_size)
        if page > total_pages and total > 0:
            page = total_pages
            members, total = await services.members_repo.list_members(
                actor.chat_id, limit=page_size, offset=(page - 1) * page_size
            )
        await query.answer()
        await _safe_edit(
            query,
            format_members_list(members, total, page, total_pages),
            reply_markup=members_list_keyboard(page, total_pages, owner_id),
        )
    elif kind == "reminders":
        res = await services.reminder_service.list_upcoming(actor, page=page)
        await query.answer()
        await _safe_edit(
            query,
            format_reminders_list(res, services.settings, is_admin_view=actor.is_admin),
            reply_markup=reminders_list_keyboard(res, actor.user_id),
        )
    else:
        await query.answer("Unknown list view.", show_alert=False)


async def _handle_search_page_callback(
    query: CallbackQuery,
    services: AppServices,
    actor: AuthorizedActor,
    parts: list[str],
    now_ts: int,
) -> None:
    if len(parts) != 3:
        await query.answer("Invalid search pagination.", show_alert=False)
        return
    token = parts[1]
    page = _parse_int(parts[2])
    if page is None:
        await query.answer("Invalid page.", show_alert=False)
        return

    pending = await services.db.get_pending_action(token, chat_id=actor.chat_id)
    if pending is None or pending.action_type != "search_page" or pending.payload is None:
        await query.answer("Search session expired. Run /search again.", show_alert=True)
        return
    if pending.expires_at_utc <= now_ts:
        await query.answer("Search session expired. Run /search again.", show_alert=True)
        return
    if pending.actor_user_id != actor.user_id:
        await query.answer("Run /search yourself to browse search results.", show_alert=True)
        return

    res = await services.search_service.search(actor.chat_id, pending.payload, page=page)
    await query.answer()
    await _safe_edit(
        query,
        format_search_results(res, services.settings, now_ts),
        reply_markup=search_results_keyboard(res, token),
    )


async def _handle_confirm_callback(
    query: CallbackQuery,
    services: AppServices,
    actor: AuthorizedActor,
    parts: list[str],
    now_ts: int,
) -> None:
    if len(parts) != 3 or parts[1] not in ("y", "n"):
        await query.answer("Invalid confirmation payload.", show_alert=False)
        return
    decision = parts[1]
    token = parts[2]

    pending = await services.db.get_pending_action(token, chat_id=actor.chat_id)
    if pending is None or pending.action_type not in ("delete_task", "delete_link"):
        await query.answer("This confirmation request is invalid or expired.", show_alert=True)
        return
    if pending.actor_user_id != actor.user_id:
        await query.answer(
            "Only the user who requested this deletion can confirm or cancel it.", show_alert=True
        )
        return
    if pending.consumed_at_utc is not None:
        await query.answer("This confirmation has already been processed.", show_alert=True)
        return
    if pending.expires_at_utc <= now_ts:
        await query.answer("This confirmation has expired.", show_alert=True)
        return

    if decision == "n":
        async with services.db.transaction() as conn:
            await services.db.consume_pending_action(
                conn, token=token, chat_id=actor.chat_id, actor_user_id=actor.user_id, now_ts=now_ts
            )
        await query.answer("Canceled")
        await _safe_edit(query, "Deletion canceled.")
        return

    if pending.action_type == "delete_task":
        task_id, canceled = await services.task_service.confirm_delete(actor, token)
        rem_note = (
            f" ({canceled} pending reminder{'s' if canceled != 1 else ''} canceled)"
            if canceled
            else ""
        )
        await query.answer(f"Task #{task_id} deleted")
        await _safe_edit(query, f"✅ <b>Task #{task_id} deleted</b>{rem_note}.")
        return

    link_id = await services.link_service.confirm_delete(actor, token)
    await query.answer(f"Link #{link_id} deleted")
    await _safe_edit(query, f"✅ <b>Link #{link_id} deleted.</b>")
