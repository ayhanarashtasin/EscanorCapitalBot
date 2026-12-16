from __future__ import annotations

from telegram import Message, MessageEntity, Update
from telegram.ext import ContextTypes

from company_assistant.handlers import (
    extract_command_args,
    get_services,
    guard_command,
    parse_positive_int,
    reply_html,
)
from company_assistant.services.links import (
    LinkError,
    extract_urls_from_text,
    parse_direct_link_args,
)
from company_assistant.services.tasks import TaskError, ValidationError
from company_assistant.ui import (
    confirm_delete_keyboard,
    esc,
    format_link_saved,
    format_links_list,
    link_saved_keyboard,
    links_list_keyboard,
)


def _extract_entity_urls_and_labels(message: Message) -> tuple[list[str], dict[str, str]]:
    """Extract URL and TEXT_LINK entity targets using Telegram UTF-16 entity parsing."""
    urls: list[str] = []
    labels: dict[str, str] = {}

    for entity in message.entities or ():
        if entity.type == MessageEntity.TEXT_LINK and entity.url:
            urls.append(entity.url)
            try:
                anchor = message.parse_entity(entity).strip()
                if anchor and not anchor.lower().startswith(("http://", "https://")):
                    labels.setdefault(entity.url, anchor)
            except Exception:
                pass
        elif entity.type == MessageEntity.URL:
            try:
                url_text = message.parse_entity(entity).strip()
                if url_text:
                    urls.append(url_text)
            except Exception:
                pass

    for entity in message.caption_entities or ():
        if entity.type == MessageEntity.TEXT_LINK and entity.url:
            urls.append(entity.url)
            try:
                anchor = message.parse_caption_entity(entity).strip()
                if anchor and not anchor.lower().startswith(("http://", "https://")):
                    labels.setdefault(entity.url, anchor)
            except Exception:
                pass
        elif entity.type == MessageEntity.URL:
            try:
                url_text = message.parse_caption_entity(entity).strip()
                if url_text:
                    urls.append(url_text)
            except Exception:
                pass

    return urls, labels


async def cmd_link(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)

    raw_args = extract_command_args(msg)
    direct_entity_urls, _ = _extract_entity_urls_and_labels(msg)
    replied = msg.reply_to_message
    source_message_id = replied.message_id if replied is not None else None

    try:
        direct_urls_in_args = extract_urls_from_text(raw_args, direct_entity_urls)
        if direct_urls_in_args:
            title, raw_url = parse_direct_link_args(raw_args, direct_entity_urls)
        elif replied is not None:
            reply_entity_urls, reply_labels = _extract_entity_urls_and_labels(replied)
            reply_text = replied.text or replied.caption or ""
            found = extract_urls_from_text(reply_text, reply_entity_urls)
            if not found:
                raise LinkError(
                    "The replied-to message does not contain a valid http:// or https:// URL."
                )
            if len(found) > 1:
                raise LinkError(
                    "The replied-to message contains multiple URLs. Save one URL directly with "
                    "/link Title https://example.com"
                )
            raw_url = found[0]
            title = raw_args or reply_labels.get(raw_url, "")
        else:
            await reply_html(
                msg,
                "Usage: <code>/link Grabbit Website https://example.com</code>\n"
                "Or reply to a message containing one URL with <code>/link [Title]</code>.",
            )
            return

        link, created = await services.link_service.save_link(
            actor,
            title=title,
            raw_url=raw_url,
            source_message_id=source_message_id,
            operation_key=f"upd:{update.update_id}",
        )
        position = await services.link_service.get_link_position(actor.chat_id, link.id)
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    await reply_html(
        msg,
        format_link_saved(link, created=created, position=position),
        reply_markup=link_saved_keyboard(link, position=position),
    )


async def cmd_removelink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Remove a link by its 1-based /links list number and shift remaining links up."""
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(
            msg, "Usage: <code>/removelink &lt;number&gt;</code> (e.g. <code>/removelink 1</code>)"
        )
        return
    try:
        number = parse_positive_int(raw.split()[0], "Link number")
        removed, remaining = await services.link_service.remove_link_by_number(actor, number)
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    shift_note = (
        f"Remaining links shifted up ({remaining} left). Use <code>/links</code> to view."
        if remaining > 0
        else "The link list is now empty."
    )
    await reply_html(
        msg,
        f"🗑 <b>Removed link #{number}:</b> {esc(removed.title)}\n{shift_note}",
    )


async def cmd_links(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw_args = extract_command_args(msg)
    try:
        page = parse_positive_int(raw_args, "Page number") if raw_args else 1
        result = await services.link_service.list_links(actor.chat_id, page=page)
    except ValidationError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}\nUsage: <code>/links [page]</code>")
        return

    await reply_html(
        msg,
        format_links_list(result),
        reply_markup=links_list_keyboard(result, actor.user_id),
    )


async def cmd_unlink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    actor = await guard_command(update, context, is_write=True)
    if actor is None or update.effective_message is None:
        return
    msg = update.effective_message
    services = get_services(context)
    raw = extract_command_args(msg)
    if not raw:
        await reply_html(msg, "Usage: <code>/unlink &lt;link_id&gt;</code>")
        return
    try:
        link_id = parse_positive_int(raw.split()[0], "Link ID")
        link, pending = await services.link_service.request_delete(actor, link_id)
    except TaskError as exc:
        await reply_html(msg, f"⚠️ {esc(str(exc))}")
        return

    text = (
        f"🗑 <b>Confirm deletion of Link #{link.id}</b>\n"
        f"{esc(link.title)}\n\n"
        f"Only <b>{esc(actor.display_name)}</b> can confirm (expires in 5 minutes)."
    )
    await reply_html(msg, text, reply_markup=confirm_delete_keyboard(pending.token))
