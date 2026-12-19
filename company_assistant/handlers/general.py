from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from company_assistant.auth import authorize_update
from company_assistant.commands import build_help_text
from company_assistant.handlers import get_services, guard_command, reply_html
from company_assistant.services.privacy import build_privacy_summary
from company_assistant.services.tasks import TaskError
from company_assistant.time_utils import TimeParseError, to_epoch
from company_assistant.ui import esc, format_task_card, tg_time

logger = logging.getLogger(__name__)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, allow_private_notice=True)
    if actor is None or update.effective_message is None:
        return
    services = get_services(context)
    mention = f"@{esc(services.bot_username)}" if services.bot_username else ""
    text = "\n".join(
        [
            "<b>Company Assistant is ready in this group.</b>",
            "<i>Tasks, numbered links, and reminders — scoped to this workspace only.</i>",
            "",
            "<blockquote>"
            f"• Add a task: <code>/todo{mention} Complete landing page</code> (or <code>/task</code>)\n"
            "• Active tasks &amp; archive: <code>/tasks</code> · <code>/done 1</code> · <code>/archive</code>\n"
            f"• Numbered links: <code>/addlink{mention} Docs https://example.com</code> · <code>/links</code> · <code>/removelink 1</code>\n"
            "• Register for assignments: <code>/whoami</code>\n"
            "• Full command reference: <code>/help</code>"
            "</blockquote>",
        ]
    )
    await reply_html(update.effective_message, text)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, allow_private_notice=True)
    if actor is None or update.effective_message is None:
        return
    services = get_services(context)
    await reply_html(update.effective_message, build_help_text(services.bot_username))


async def cmd_privacy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, allow_private_notice=True)
    if actor is None or update.effective_message is None:
        return
    services = get_services(context)
    await reply_html(update.effective_message, build_privacy_summary(services.settings))


async def handle_reply_prompt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Process targeted replies to short-lived bot prompts (e.g. Set deadline button).

    Strictly ignores all ordinary group messages without logging or storing them.
    """
    msg = update.effective_message
    if msg is None or msg.reply_to_message is None or not msg.text:
        return
    if msg.text.startswith("/"):
        return
    replied = msg.reply_to_message
    if replied.from_user is None or not replied.from_user.is_bot:
        return

    services = get_services(context)
    if context.bot.id and replied.from_user.id != context.bot.id:
        return

    actor, _ = authorize_update(update, services.settings)
    if actor is None:
        return

    now_ts = to_epoch(services.clock())
    pending = await services.db.find_pending_action_by_payload(
        chat_id=actor.chat_id,
        actor_user_id=actor.user_id,
        action_type="prompt_deadline",
        payload=str(replied.message_id),
        now_ts=now_ts,
    )
    if pending is None or pending.target_id is None:
        return

    try:
        updated, is_past = await services.task_service.set_deadline(
            actor, pending.target_id, msg.text.strip()
        )
    except (TaskError, TimeParseError) as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    async with services.db.transaction() as conn:
        await services.db.consume_pending_action(
            conn,
            token=pending.token,
            chat_id=actor.chat_id,
            actor_user_id=actor.user_id,
            now_ts=now_ts,
        )

    details = await services.task_service.get_task_details(actor.chat_id, updated.id)
    position = await services.task_service.get_task_position(actor.chat_id, updated.id)
    display_num = position if position is not None else updated.id
    due_html = tg_time(updated.due_at_utc or now_ts, services.settings)
    overdue_note = " (⚠️ already overdue)" if is_past else ""
    header = f"✅ <b>Task #{display_num} deadline updated:</b> {due_html}{overdue_note}"
    await reply_html(
        msg,
        format_task_card(details, services.settings, now_ts, header=header),
    )


async def handle_group_migration(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle Telegram group-to-supergroup migration safely without silent re-trust."""
    msg = update.effective_message
    chat = update.effective_chat
    if msg is None or chat is None:
        return
    services = get_services(context)
    if chat.id != services.settings.allowed_chat_id:
        return
    if msg.migrate_to_chat_id is None:
        return

    logger.warning(
        "Approved group %s migrated to supergroup %s. Bot will NOT silently trust the new chat ID. "
        "Stop the bot, back up SQLite, run `python -m company_assistant migrate-group "
        "--old-chat-id %s --new-chat-id %s --confirm-migrate`, update ALLOWED_CHAT_ID in .env, and restart.",
        chat.id,
        msg.migrate_to_chat_id,
        chat.id,
        msg.migrate_to_chat_id,
    )
