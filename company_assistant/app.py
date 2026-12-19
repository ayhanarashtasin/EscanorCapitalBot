from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path
from typing import Any

from telegram import BotCommandScopeChat, LinkPreviewOptions, MessageEntity, Update
from telegram.constants import ParseMode
from telegram.error import Conflict, TelegramError
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    Defaults,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegram.request import BaseRequest, HTTPXRequest

from company_assistant.auth import RateLimiter, is_valid_human_user
from company_assistant.commands import COMMAND_NAMES, build_bot_commands
from company_assistant.config import Settings, sanitize_secret
from company_assistant.db import Database, run_scheduled_backup
from company_assistant.handlers import AppServices
from company_assistant.handlers.callbacks import handle_callback
from company_assistant.handlers.general import (
    cmd_help,
    cmd_privacy,
    cmd_start,
    handle_group_migration,
    handle_reply_prompt,
)
from company_assistant.handlers.links import cmd_link, cmd_links, cmd_removelink, cmd_unlink
from company_assistant.handlers.members import cmd_members, cmd_whoami
from company_assistant.handlers.reminders import (
    cmd_cancelreminder,
    cmd_remind,
    cmd_reminders,
    cmd_remindme,
)
from company_assistant.handlers.search import cmd_search
from company_assistant.handlers.tasks import (
    cmd_archive,
    cmd_assign,
    cmd_cleartasks,
    cmd_deadline,
    cmd_delete,
    cmd_done,
    cmd_edit,
    cmd_inprogress,
    cmd_mytasks,
    cmd_pending,
    cmd_priority,
    cmd_removetask,
    cmd_reopen,
    cmd_task,
    cmd_tasks,
)
from company_assistant.repositories import (
    LinkRepository,
    MemberRepository,
    ReminderRepository,
    TaskRepository,
)
from company_assistant.services import (
    LinkService,
    PrivacyService,
    ReminderService,
    SearchService,
    TaskService,
)
from company_assistant.time_utils import Clock, utc_now

logger = logging.getLogger(__name__)

_COMMAND_HANDLERS = {
    "todo": cmd_task,
    "task": cmd_task,
    "tasks": cmd_tasks,
    "removetask": cmd_removetask,
    "cleartasks": cmd_cleartasks,
    "archive": cmd_archive,
    "assign": cmd_assign,
    "mytasks": cmd_mytasks,
    "done": cmd_done,
    "pending": cmd_pending,
    "deadline": cmd_deadline,
    "addlink": cmd_link,
    "removelink": cmd_removelink,
    "link": cmd_link,
    "links": cmd_links,
    "search": cmd_search,
    "remind": cmd_remind,
    "remindme": cmd_remindme,
    "help": cmd_help,
    "start": cmd_start,
    "whoami": cmd_whoami,
    "members": cmd_members,
    "inprogress": cmd_inprogress,
    "reopen": cmd_reopen,
    "edit": cmd_edit,
    "priority": cmd_priority,
    "delete": cmd_delete,
    "unlink": cmd_unlink,
    "reminders": cmd_reminders,
    "cancelreminder": cmd_cancelreminder,
    "privacy": cmd_privacy,
}


class FlexibleCommandHandler(CommandHandler):
    """CommandHandler that still matches when copy-pasted commands have a leading code/bold entity."""

    def check_update(self, update: object):
        result = super().check_update(update)
        if result is not None:
            return result
        if not (isinstance(update, Update) and update.effective_message):
            return None
        message = update.effective_message
        if not (message.text and message.text.startswith("/") and message.get_bot()):
            return None

        # Match a BOT_COMMAND entity at offset 0 even if Telegram placed a CODE/BOLD entity first,
        # OR a plain monospace-wrapped `/cmd[@bot]` copied from formatted chat text.
        cmd_entity = next(
            (
                e
                for e in (message.entities or ())
                if e.type == MessageEntity.BOT_COMMAND and e.offset == 0
            ),
            None,
        )
        if cmd_entity is not None:
            command = message.text[1 : cmd_entity.length]
        elif any(e.type == MessageEntity.CODE and e.offset == 0 for e in (message.entities or ())):
            first_token = message.text.split(maxsplit=1)[0]
            command = first_token[1:]
        else:
            return None

        args = message.text.split()[1:]
        bot_username = message.get_bot().username or ""
        command_parts = command.split("@")
        command_parts.append(bot_username)
        if not (
            command_parts[0].lower() in self.commands
            and command_parts[1].lower() == bot_username.lower()
        ):
            return None
        if not self._check_correct_args(args):
            return None
        filter_result = self.filters.check_update(update)
        if filter_result:
            return args, filter_result
        return False


# Verify zero drift between COMMAND_REGISTRY and wired CommandHandlers at import time.
if frozenset(_COMMAND_HANDLERS.keys()) != COMMAND_NAMES:
    raise RuntimeError(f"Command handler mismatch: {set(_COMMAND_HANDLERS) ^ set(COMMAND_NAMES)}")


def create_services(
    settings: Settings,
    *,
    db: Database | None = None,
    clock: Clock = utc_now,
) -> AppServices:
    database = db if db is not None else Database(settings.database_path)
    members_repo = MemberRepository(database)
    tasks_repo = TaskRepository(database)
    links_repo = LinkRepository(database)
    reminders_repo = ReminderRepository(database)
    rate_limiter = RateLimiter(clock=clock)

    task_service = TaskService(database, tasks_repo, members_repo, settings, clock=clock)
    link_service = LinkService(database, links_repo, settings, clock=clock)
    search_service = SearchService(tasks_repo, links_repo, settings)
    reminder_service = ReminderService(
        reminders_repo,
        tasks_repo,
        members_repo,
        task_service,
        settings,
        rate_limiter=rate_limiter,
        clock=clock,
    )
    privacy_service = PrivacyService(database, settings, clock=clock)
    return AppServices(
        settings=settings,
        db=database,
        members_repo=members_repo,
        tasks_repo=tasks_repo,
        links_repo=links_repo,
        reminders_repo=reminders_repo,
        task_service=task_service,
        link_service=link_service,
        search_service=search_service,
        reminder_service=reminder_service,
        privacy_service=privacy_service,
        rate_limiter=rate_limiter,
        clock=clock,
    )


async def _background_worker(app: Application) -> None:
    services: AppServices = app.bot_data["services"]
    poll_interval = services.settings.reminder_poll_seconds
    purge_ticks = max(1, 3600 // max(1, poll_interval))
    tick = 0

    while True:
        try:
            await services.reminder_service.process_due_reminders(app.bot)
            await services.reminder_service.process_daily_digest_if_due(app.bot)
            if tick % purge_ticks == 0:
                stats = await services.privacy_service.purge_expired()
                if stats.purged_tasks or stats.purged_links or stats.pruned_updates:
                    logger.info(
                        "Retention purge completed: tasks=%d links=%d updates=%d pending=%d",
                        stats.purged_tasks,
                        stats.purged_links,
                        stats.pruned_updates,
                        stats.pruned_pending_actions,
                    )
                if (
                    services.db.path is not None
                    and services.settings.backup_dir is not None
                    and services.settings.backup_interval_hours > 0
                ):
                    bkp = await asyncio.to_thread(
                        run_scheduled_backup,
                        services.db.path,
                        services.settings.backup_dir,
                        interval_hours=services.settings.backup_interval_hours,
                        retention_count=services.settings.backup_retention_count,
                        now_utc=services.clock(),
                    )
                    if bkp is not None:
                        logger.info("Scheduled online SQLite backup created: %s", bkp.name)
            tick += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "Background worker error: %s",
                sanitize_secret(f"{type(exc).__name__}: {exc}", services.settings.bot_token),
            )
        await asyncio.sleep(poll_interval)


async def _post_init(app: Application) -> None:
    services: AppServices = app.bot_data["services"]

    # Guard against accidental ephemeral storage when a Railway persistent volume is mounted.
    railway_mount = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    if railway_mount and services.db.path is not None:
        mount_path = Path(railway_mount).resolve()
        db_resolved = services.db.path.resolve()
        if not db_resolved.is_relative_to(mount_path):
            logger.warning(
                "RAILWAY_VOLUME_MOUNT_PATH is %s, but DATABASE_PATH (%s) is outside the mounted "
                "volume! Set DATABASE_PATH=%s/assistant.sqlite3 so data survives redeploys.",
                mount_path,
                db_resolved,
                railway_mount,
            )

    await services.db.connect()
    applied = await services.db.migrate()
    if applied:
        logger.info("Applied database migrations: %s", ", ".join(applied))

    me = await app.bot.get_me()
    services.bot_username = me.username
    logger.info("Authenticated as bot @%s (id=%s)", me.username, me.id)

    # Detect conflicting webhook without automatically deleting it or pending updates.
    webhook = await app.bot.get_webhook_info()
    if webhook and webhook.url:
        raise RuntimeError(
            "This bot currently has an active webhook configured in Telegram, which conflicts "
            "with long polling. Inspect/remove the webhook manually with owner approval before "
            "starting polling (this application will NOT delete webhooks or pending updates automatically)."
        )

    # Warn if unrelated global commands exist without clearing other scopes automatically.
    try:
        default_cmds = await app.bot.get_my_commands()
        if default_cmds:
            logger.warning(
                "Existing global/default command menu detected (%d commands). "
                "Registering Company Assistant commands strictly for chat_id=%s without clearing other scopes.",
                len(default_cmds),
                services.settings.allowed_chat_id,
            )
    except TelegramError:
        pass

    await app.bot.set_my_commands(
        build_bot_commands(),
        scope=BotCommandScopeChat(chat_id=services.settings.allowed_chat_id),
    )
    logger.info(
        "Registered %d commands for allowed chat_id=%s",
        len(COMMAND_NAMES),
        services.settings.allowed_chat_id,
    )

    if app.bot_data.get("start_worker", True):
        app.bot_data["worker_task"] = asyncio.create_task(
            _background_worker(app), name="company-assistant-worker"
        )


async def _post_stop(app: Application) -> None:
    logger.info("Graceful shutdown: stopping background reminder/maintenance worker...")
    worker: asyncio.Task[Any] | None = app.bot_data.pop("worker_task", None)
    if worker is not None:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker


async def _post_shutdown(app: Application) -> None:
    services: AppServices = app.bot_data["services"]
    await services.db.close()
    logger.info("Graceful shutdown complete: SQLite WAL checkpointed and closed.")


async def _log_update_metadata(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Log minimal non-content metadata for incoming updates to aid diagnostics safely."""
    msg = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if update.callback_query is not None:
        logger.info(
            "Update update_id=%s kind=callback chat_id=%s chat_type=%s user_id=%s",
            update.update_id,
            chat.id if chat else None,
            chat.type if chat else None,
            user.id if user else None,
        )
        return
    if msg is not None and (
        (msg.entities and msg.entities[0].type == "bot_command") or (msg.text or "").startswith("/")
    ):
        ent0 = msg.entities[0].type if msg.entities else None
        logger.info(
            "Update update_id=%s kind=command chat_id=%s chat_type=%s user_id=%s is_bot=%s "
            "has_sender_chat=%s is_topic=%s thread_id=%s ent0=%s edited=%s",
            update.update_id,
            chat.id if chat else None,
            chat.type if chat else None,
            user.id if user else None,
            user.is_bot if user else None,
            msg.sender_chat is not None,
            bool(msg.is_topic_message),
            msg.message_thread_id,
            ent0,
            update.edited_message is not None,
        )


async def _error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    services: AppServices | None = context.application.bot_data.get("services")
    token = services.settings.bot_token if services else None
    err = context.error
    safe_msg = sanitize_secret(f"{type(err).__name__}: {err}", token)

    if isinstance(err, Conflict):
        logger.critical(
            "Telegram polling Conflict detected (%s). Another bot instance or discovery session "
            "is polling with the same token, or a webhook is active. Stopping this process.",
            safe_msg,
        )
        context.application.stop_running()
        return

    update_id = update.update_id if isinstance(update, Update) else None
    logger.error("Unhandled error processing update_id=%s: %s", update_id, safe_msg)


def build_application(
    settings: Settings,
    *,
    db: Database | None = None,
    clock: Clock = utc_now,
    request: BaseRequest | None = None,
    get_updates_request: BaseRequest | None = None,
    start_worker: bool = True,
) -> Application:
    """Build the configured python-telegram-bot Application with lifecycle hooks and handlers."""
    defaults = Defaults(
        parse_mode=ParseMode.HTML,
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
    builder = (
        ApplicationBuilder()
        .token(settings.bot_token)
        .defaults(defaults)
        .concurrent_updates(False)
        .post_init(_post_init)
        .post_stop(_post_stop)
        .post_shutdown(_post_shutdown)
    )
    # Keep HTTP connection pools tiny for low RAM consumption on free/small worker tiers.
    effective_request = request or HTTPXRequest(
        connection_pool_size=4,
        read_timeout=10.0,
        write_timeout=10.0,
        connect_timeout=10.0,
    )
    effective_poll_request = get_updates_request or HTTPXRequest(
        connection_pool_size=2,
        read_timeout=40.0,
        connect_timeout=10.0,
    )
    builder = builder.request(effective_request).get_updates_request(effective_poll_request)

    app = builder.build()
    app.bot_data["services"] = create_services(settings, db=db, clock=clock)
    app.bot_data["start_worker"] = start_worker

    app.add_handler(TypeHandler(Update, _log_update_metadata), group=-1)

    for name, handler_fn in _COMMAND_HANDLERS.items():
        app.add_handler(FlexibleCommandHandler(name, handler_fn))

    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.StatusUpdate.MIGRATE, handle_group_migration))
    app.add_handler(
        MessageHandler(
            filters.ChatType.GROUPS & filters.REPLY & filters.TEXT & (~filters.COMMAND),
            handle_reply_prompt,
        )
    )
    app.add_error_handler(_error_handler)
    return app


def run_bot(settings: Settings) -> None:
    """Run the bot with a single low-overhead long-polling worker (preserving pending updates)."""
    app = build_application(settings)
    app.run_polling(
        poll_interval=0.0,
        timeout=30,
        bootstrap_retries=5,
        drop_pending_updates=False,
        allowed_updates=["message", "callback_query"],
    )


def build_discovery_application(
    bot_token: str,
    *,
    request: BaseRequest | None = None,
    get_updates_request: BaseRequest | None = None,
    output_fn=print,
) -> Application:
    """Build temporary discovery-only Application.

    Performs zero DB writes, registers no commands, sends no unsolicited messages,
    and prints ONLY chat_id + user_id for explicit `/chatid@<bot_username>` in a group.
    """

    async def _discover_post_init(app: Application) -> None:
        me = await app.bot.get_me()
        webhook = await app.bot.get_webhook_info()
        if webhook and webhook.url:
            raise RuntimeError(
                "An active webhook is currently set on this bot, which prevents polling discovery. "
                "Inspect/resolve the webhook with owner approval first; discovery will NOT delete it automatically."
            )
        app.bot_data["discover_username"] = (me.username or "").lower()
        output_fn(f"Discovery active for @{me.username} (no DB writes, no commands registered).")
        output_fn(f"In your Telegram group, send: /chatid@{me.username}")
        output_fn("Press Ctrl+C to stop discovery once you have recorded the IDs.")

    async def _handle_chatid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        chat = update.effective_chat
        if msg is None or chat is None or chat.type not in ("group", "supergroup"):
            return
        if msg.sender_chat is not None or not is_valid_human_user(msg.from_user):
            return
        bot_uname = context.application.bot_data.get("discover_username", "")
        if not bot_uname:
            return
        first_token = (msg.text or "").split(maxsplit=1)[0].lower()
        if first_token != f"/chatid@{bot_uname}":
            return
        assert msg.from_user is not None
        output_fn(f"Chat ID: {chat.id} | User ID: {msg.from_user.id}")

    async def _discover_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        err = context.error
        if isinstance(err, Conflict):
            output_fn(
                "ERROR: Telegram polling conflict detected. Ensure normal bot polling is stopped "
                "before running discovery."
            )
            context.application.stop_running()
            return
        logger.error(
            "Discovery error: %s", sanitize_secret(f"{type(err).__name__}: {err}", bot_token)
        )

    builder = ApplicationBuilder().token(bot_token).post_init(_discover_post_init)
    if request is not None:
        builder = builder.request(request)
    if get_updates_request is not None:
        builder = builder.get_updates_request(get_updates_request)

    app = builder.build()
    app.add_handler(CommandHandler("chatid", _handle_chatid))
    app.add_error_handler(_discover_error)
    return app


def run_discovery(bot_token: str) -> None:
    app = build_discovery_application(bot_token)
    app.run_polling(
        drop_pending_updates=False,
        allowed_updates=["message"],
    )
