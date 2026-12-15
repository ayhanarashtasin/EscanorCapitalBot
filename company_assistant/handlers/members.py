from __future__ import annotations

from telegram import Update
from telegram.ext import ContextTypes

from company_assistant.handlers import (
    extract_command_args,
    get_services,
    guard_command,
    make_member_verifier,
    parse_positive_int,
    reply_html,
)
from company_assistant.services.tasks import ValidationError
from company_assistant.time_utils import to_epoch
from company_assistant.ui import esc, format_members_list, members_list_keyboard


async def cmd_whoami(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context)
    if actor is None or update.effective_message is None:
        return
    services = get_services(context)

    # Best-effort membership verification when Telegram allows getChatMember.
    verifier = make_member_verifier(context)
    live_status = await verifier(actor.chat_id, actor.user_id)
    if live_status is not None:
        await services.members_repo.set_membership_status(
            chat_id=actor.chat_id,
            user_id=actor.user_id,
            status=live_status,
            now_ts=to_epoch(services.clock()),
        )

    role = "Configured Bot Admin" if actor.is_admin else "Group Member"
    uname_line = (
        f"Username: @{esc(actor.username)}" if actor.username else "Username: <i>not set</i>"
    )
    text = "\n".join(
        [
            "👤 <b>Registered Member Identity</b>",
            f"Name: {esc(actor.display_name)}",
            uname_line,
            f"Numeric User ID: <code>{actor.user_id}</code>",
            f"Role: {role}",
            "<i>You can now be assigned tasks by name, numeric ID, or button.</i>",
        ]
    )
    await reply_html(update.effective_message, text)


async def cmd_members(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context)
    if actor is None or update.effective_message is None:
        return
    services = get_services(context)
    raw_args = extract_command_args(update.effective_message)
    try:
        page = parse_positive_int(raw_args, "Page number") if raw_args else 1
    except ValidationError as exc:
        await reply_html(
            update.effective_message, f"⚠️ {esc(str(exc))}\nUsage: <code>/members [page]</code>"
        )
        return

    page_size = services.settings.page_size
    members, total = await services.members_repo.list_members(
        actor.chat_id,
        limit=page_size,
        offset=(page - 1) * page_size,
    )
    total_pages = max(1, (total + page_size - 1) // page_size)
    if page > total_pages and total > 0:
        page = total_pages
        members, total = await services.members_repo.list_members(
            actor.chat_id,
            limit=page_size,
            offset=(page - 1) * page_size,
        )

    text = format_members_list(members, total, page, total_pages)
    kb = members_list_keyboard(page, total_pages, actor.user_id)
    await reply_html(update.effective_message, text, reply_markup=kb)
