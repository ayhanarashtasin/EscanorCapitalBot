from __future__ import annotations

import re

from telegram import Update
from telegram.ext import ContextTypes

from company_assistant.handlers import (
    extract_command_args,
    get_services,
    guard_command,
    parse_positive_int,
    reply_html,
)
from company_assistant.services.search import SearchError
from company_assistant.services.tasks import ValidationError
from company_assistant.time_utils import to_epoch
from company_assistant.ui import esc, format_search_results, search_results_keyboard

_PAGE_FLAG_RE = re.compile(r"(?:^|\s)--page(?:\s+(\S+))?\s*$")
SEARCH_PAGINATION_TTL_SECONDS = 1800


def parse_search_args(raw: str) -> tuple[str, int]:
    """Parse `<query> [--page N]` cleanly, rejecting malformed page arguments."""
    text = raw.strip()
    if not text:
        raise SearchError("Usage: /search <query> [--page N]")

    page = 1
    match = _PAGE_FLAG_RE.search(text)
    if match is not None:
        raw_page = match.group(1)
        if raw_page is None:
            raise SearchError("Missing page number after --page. Example: /search Grabbit --page 2")
        page = parse_positive_int(raw_page, "Page number")
        text = text[: match.start()].strip()

    if not text:
        raise SearchError(
            "Please provide a search term before --page. Example: /search Grabbit --page 2"
        )
    return text, page


async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(
            msg, "Usage: <code>/search Grabbit</code> or <code>/search Grabbit --page 2</code>"
        )
        return

    try:
        query, page = parse_search_args(raw)
        result = await services.search_service.search(actor.chat_id, query, page=page)
    except ValidationError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    now_ts = to_epoch(services.clock())
    kb = None
    if result.total > 0:
        pending = await services.db.create_pending_action(
            chat_id=actor.chat_id,
            actor_user_id=actor.user_id,
            action_type="search_page",
            target_id=None,
            payload=result.query,
            now_ts=now_ts,
            ttl_seconds=SEARCH_PAGINATION_TTL_SECONDS,
        )
        kb = search_results_keyboard(result, pending.token)

    await reply_html(
        msg,
        format_search_results(result, services.settings, now_ts),
        reply_markup=kb,
    )
