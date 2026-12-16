from __future__ import annotations

import logging
from dataclasses import dataclass

from telegram import LinkPreviewOptions, Message, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, TelegramError
from telegram.ext import ContextTypes

from company_assistant.auth import AuthorizedActor, RateLimiter, authorize_update
from company_assistant.config import Settings
from company_assistant.db import Database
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
from company_assistant.services.tasks import MemberStatusFetcher, ValidationError
from company_assistant.time_utils import Clock, to_epoch

logger = logging.getLogger(__name__)

USER_WRITE_LIMIT_PER_MIN = 20
GROUP_WRITE_LIMIT_PER_MIN = 60


@dataclass(slots=True)
class AppServices:
    settings: Settings
    db: Database
    members_repo: MemberRepository
    tasks_repo: TaskRepository
    links_repo: LinkRepository
    reminders_repo: ReminderRepository
    task_service: TaskService
    link_service: LinkService
    search_service: SearchService
    reminder_service: ReminderService
    privacy_service: PrivacyService
    rate_limiter: RateLimiter
    clock: Clock
    bot_username: str | None = None


def get_services(context: ContextTypes.DEFAULT_TYPE) -> AppServices:
    return context.application.bot_data["services"]


async def reply_html(
    message: Message,
    text: str,
    *,
    reply_markup=None,
) -> Message:
    kwargs: dict[str, object] = {
        "parse_mode": ParseMode.HTML,
        "reply_markup": reply_markup,
        "link_preview_options": LinkPreviewOptions(is_disabled=True),
    }
    # In Telegram Forum supergroups, only non-General topics set is_topic_message=True.
    # Passing message_thread_id in #General can trigger BadRequest: message thread not found.
    if message.is_topic_message and message.message_thread_id is not None:
        kwargs["message_thread_id"] = message.message_thread_id
    sent = await message.reply_text(text, **kwargs)  # type: ignore[arg-type]
    logger.info(
        "Sent reply chat_id=%s msg_id=%s thread_id=%s",
        message.chat_id,
        sent.message_id,
        kwargs.get("message_thread_id"),
    )
    return sent


def extract_command_args(message: Message) -> str:
    """Return raw text after the leading /command[@bot], preserving newlines."""
    text = message.text or ""
    if not text.startswith("/"):
        return text.strip()
    idx = 0
    length = len(text)
    while idx < length and not text[idx].isspace():
        idx += 1
    return text[idx:].strip()


def parse_positive_int(raw: str, label: str) -> int:
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValidationError(f"{label} must be a positive integer, got {raw!r}.") from exc
    if value < 1:
        raise ValidationError(f"{label} must be 1 or greater.")
    return value


def make_member_verifier(context: ContextTypes.DEFAULT_TYPE) -> MemberStatusFetcher:
    """Wrap Telegram getChatMember with graceful fallback when bot lacks admin rights."""

    async def _verify(chat_id: int, user_id: int) -> str | None:
        try:
            chat_member = await context.bot.get_chat_member(chat_id=chat_id, user_id=user_id)
            return str(chat_member.status)
        except (Forbidden, BadRequest, TelegramError):
            return None

    return _verify


async def guard_command(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    is_write: bool = False,
    allow_private_notice: bool = False,
) -> AuthorizedActor | None:
    """Enforce group allowlist, human actor check, rate limiting, and member registration."""
    services = get_services(context)
    actor, denial = authorize_update(update, services.settings)
    msg = update.effective_message

    if actor is None:
        chat = update.effective_chat
        user = update.effective_user
        logger.warning(
            "Denied command update_id=%s chat_id=%s chat_type=%s user_id=%s is_bot=%s reason=%s",
            update.update_id,
            chat.id if chat else None,
            chat.type if chat else None,
            user.id if user else None,
            user.is_bot if user else None,
            denial,
        )
        if denial == "private_chat" and allow_private_notice and msg is not None:
            await reply_html(
                msg,
                "This bot only operates inside its configured company group. "
                "No workspace data is accessible from private chats.",
            )
        elif (
            denial == "anonymous"
            and msg is not None
            and update.effective_chat is not None
            and update.effective_chat.id == services.settings.allowed_chat_id
        ):
            await reply_html(
                msg,
                "Anonymous group-admin messages cannot run bot commands. "
                "Use a regular member account so actions can be attributed safely.",
            )
        return None

    if is_write:
        user_ok = services.rate_limiter.allow(
            "write_user",
            actor.user_id,
            limit=USER_WRITE_LIMIT_PER_MIN,
            window_seconds=60,
        )
        group_ok = services.rate_limiter.allow(
            "write_group",
            actor.chat_id,
            limit=GROUP_WRITE_LIMIT_PER_MIN,
            window_seconds=60,
        )
        if not (user_ok and group_ok):
            if msg is not None:
                await reply_html(
                    msg,
                    "Slow down a moment — rate limit reached for write commands. Try again shortly.",
                )
            return None

    await services.members_repo.upsert_member(
        chat_id=actor.chat_id,
        user_id=actor.user_id,
        username=actor.username,
        display_name=actor.display_name,
        now_ts=to_epoch(services.clock()),
    )
    return actor
