from __future__ import annotations

import html
from typing import TYPE_CHECKING

from telegram import CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup

from company_assistant.config import Settings
from company_assistant.models import (
    Link,
    Member,
    SearchResult,
    Task,
    TaskPriority,
    TaskStatus,
)
from company_assistant.services.links import LinkPageResult
from company_assistant.services.reminders import ReminderPageResult
from company_assistant.services.search import SearchPageResult
from company_assistant.services.tasks import PageResult, TaskDetails
from company_assistant.time_utils import format_local, format_local_short

if TYPE_CHECKING:
    from company_assistant.auth import AuthorizedActor

MAX_MESSAGE_LEN = 3900
MAX_CALLBACK_BYTES = 64
MAX_COPY_TEXT_LEN = 256

_STATUS_LABELS = {
    TaskStatus.OPEN: "Open",
    TaskStatus.IN_PROGRESS: "In Progress",
    TaskStatus.DONE: "Done",
}

_STATUS_ICONS = {
    TaskStatus.OPEN: "○",
    TaskStatus.IN_PROGRESS: "⏳",
    TaskStatus.DONE: "✅",
}

_PRIORITY_LABELS = {
    TaskPriority.LOW: "Low",
    TaskPriority.NORMAL: "Normal",
    TaskPriority.HIGH: "High",
}

_PRIORITY_BADGES = {
    TaskPriority.LOW: " · Low",
    TaskPriority.NORMAL: "",
    TaskPriority.HIGH: " · High",
}


def esc(text: str) -> str:
    """Safely HTML-escape untrusted user content."""
    return html.escape(text, quote=True)


def truncate_plain(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    if max_len <= 1:
        return text[:max_len]
    return text[: max_len - 1].rstrip() + "…"


def _escape_truncated(text: str, max_escaped_len: int) -> str:
    """Truncate plain text and HTML-escape so the escaped output fits within max_escaped_len."""
    limit = min(len(text), max_escaped_len)
    while limit > 0:
        escaped = esc(truncate_plain(text, limit))
        if len(escaped) <= max_escaped_len:
            return escaped
        limit = max(0, limit - max(1, len(escaped) - max_escaped_len))
    return ""


def cb_data(value: str) -> str:
    """Validate Telegram's strict 1..64 UTF-8 byte callback_data constraint."""
    encoded = value.encode("utf-8")
    if not (1 <= len(encoded) <= MAX_CALLBACK_BYTES):
        raise ValueError(
            f"Invalid callback_data length ({len(encoded)} bytes; must be 1..{MAX_CALLBACK_BYTES}): {value!r}"
        )
    return value


def tg_time(unix_ts: int, settings: Settings, *, short: bool = False, fmt: str = "wDT") -> str:
    """Format a timestamp with Bot API 9.5+ <tg-time> while keeping a readable local fallback."""
    fallback = (
        format_local_short(unix_ts, settings.tz, settings.timezone_name)
        if short
        else format_local(unix_ts, settings.tz, settings.timezone_name)
    )
    return f'<tg-time unix="{int(unix_ts)}" format="{fmt}">{esc(fallback)}</tg-time>'


def format_member_plain(
    member: Member | None,
    user_id: int | None,
    *,
    include_username: bool = True,
) -> str:
    if member is not None:
        if include_username and member.username:
            return f"{member.display_name} (@{member.username})"
        return member.display_name
    if user_id is not None:
        return f"User {user_id}"
    return "Unassigned"


def format_member_mention(member: Member | None, user_id: int | None) -> str:
    if member is not None:
        label = esc(member.display_name)
        return f'<a href="tg://user?id={member.user_id}">{label}</a>'
    if user_id is not None:
        return f'<a href="tg://user?id={user_id}">User {user_id}</a>'
    return "Unassigned"


def _fit_lines(lines: list[str], *, max_len: int = MAX_MESSAGE_LEN) -> str:
    """Join lines safely within Telegram's message limit without cutting mid-HTML-tag."""
    out: list[str] = []
    current_len = 0
    for line in lines:
        add_len = len(line) + (1 if out else 0)
        if current_len + add_len > max_len - 40:
            out.append("<i>… (output truncated to fit Telegram limits)</i>")
            break
        out.append(line)
        current_len += add_len
    return "\n".join(out)


def _wrap_blockquote(
    body_lines: list[str],
    *,
    expandable: bool = False,
    max_len: int = MAX_MESSAGE_LEN - 250,
) -> str:
    """Wrap pre-escaped HTML lines inside a Telegram blockquote, guarding length cleanly."""
    inner = _fit_lines(body_lines, max_len=max_len)
    tag = "blockquote expandable" if expandable else "blockquote"
    return f"<{tag}>{inner}</blockquote>"


def format_whoami(actor: AuthorizedActor) -> str:
    role = "Configured Bot Admin" if actor.is_admin else "Group Member"
    uname_html = f"@{esc(actor.username)}" if actor.username else "<i>not set</i>"
    body = [
        f"Name: <b>{esc(actor.display_name)}</b>",
        f"Username: {uname_html}",
        f"User ID: <code>{actor.user_id}</code>",
    ]
    return (
        f"<b>Registered Member</b>\n{role}\n\n"
        f"{_wrap_blockquote(body)}\n\n"
        "<i>You can now be assigned tasks by name, user ID, or button.</i>"
    )


def whoami_keyboard(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Copy user ID", copy_text=CopyTextButton(text=str(user_id)))]]
    )


def format_confirm_delete(
    kind_label: str,
    item_id: int,
    title: str,
    actor_name: str,
    *,
    extra_note: str | None = None,
) -> str:
    note = f"{extra_note} " if extra_note else ""
    return (
        f"<b>Delete {esc(kind_label)} #{item_id}?</b>\n\n"
        f"{_wrap_blockquote([_escape_truncated(title, 220)])}\n\n"
        f"<i>{esc(note)}Only {esc(actor_name)} can confirm (expires in 5 min).</i>"
    )


def format_task_card(
    details: TaskDetails,
    settings: Settings,
    now_ts: int,
    *,
    header: str | None = None,
    include_description: bool = False,
) -> str:
    task = details.task
    status_label = _STATUS_LABELS[task.status]
    if task.status != TaskStatus.DONE and task.due_at_utc is not None and task.due_at_utc < now_ts:
        status_label += " · ⚠️ Overdue"

    assigned_text = (
        "Unassigned"
        if task.assigned_to is None
        else esc(format_member_plain(details.assignee, task.assigned_to))
    )
    deadline_html = "Not set" if task.due_at_utc is None else tg_time(task.due_at_utc, settings)
    creator_text = (
        esc(format_member_plain(details.creator, task.created_by))
        if task.created_by is not None
        else "Redacted"
    )

    heading = (
        header
        or f"{_STATUS_ICONS[task.status]} <b>Task #{task.id}</b> — {esc(truncate_plain(task.title, 56))}"
    )
    body: list[str] = [f"<b>{esc(task.title)}</b>"]

    long_description: str | None = None
    if include_description and task.description:
        if len(task.description) > 220:
            long_description = _escape_truncated(task.description, 2200)
        else:
            body.append(f"<i>{esc(task.description)}</i>")
    elif task.description:
        preview = truncate_plain(task.description.replace("\n", " "), 120)
        body.append(f"<i>{esc(preview)}</i>")

    body.extend(
        [
            "",
            f"Status: <b>{status_label}</b>",
            f"Assigned to: {assigned_text}",
            f"Priority: {_PRIORITY_LABELS[task.priority]}",
            f"Deadline: {deadline_html}",
            f"Created by: {creator_text}",
        ]
    )

    if task.status == TaskStatus.DONE and task.completed_at_utc is not None:
        comp_at = tg_time(task.completed_at_utc, settings)
        comp_by = (
            esc(format_member_plain(details.completed_by, task.completed_by))
            if details.completed_by is not None
            else "Unknown"
        )
        body.append(f"Completed: {comp_at} by {comp_by}")

    parts = [heading, _wrap_blockquote(body)]
    if long_description is not None:
        parts.append(f"<blockquote expandable>{long_description}</blockquote>")
    return "\n\n".join(parts)


def task_card_keyboard(task: Task, *, expanded: bool = False) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if task.status == TaskStatus.OPEN:
        rows.append(
            [
                InlineKeyboardButton(
                    "Start", callback_data=cb_data(f"t:s:{task.id}"), style="primary"
                ),
                InlineKeyboardButton(
                    "Complete", callback_data=cb_data(f"t:d:{task.id}"), style="success"
                ),
            ]
        )
    elif task.status == TaskStatus.IN_PROGRESS:
        rows.append(
            [
                InlineKeyboardButton(
                    "Complete", callback_data=cb_data(f"t:d:{task.id}"), style="success"
                ),
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    "Reopen", callback_data=cb_data(f"t:r:{task.id}"), style="primary"
                ),
            ]
        )

    secondary_row = [
        InlineKeyboardButton("Assign", callback_data=cb_data(f"t:a:{task.id}:1")),
        InlineKeyboardButton("Deadline", callback_data=cb_data(f"t:dl:{task.id}")),
    ]
    if expanded:
        secondary_row.append(
            InlineKeyboardButton("Refresh", callback_data=cb_data(f"t:v:{task.id}"))
        )
    rows.append(secondary_row)

    if expanded:
        rows.append(
            [
                InlineKeyboardButton(
                    f"✓ {label}" if task.priority == prio else label,
                    callback_data=cb_data(f"t:p:{task.id}:{code}"),
                )
                for prio, code, label in (
                    (TaskPriority.LOW, "L", "Low"),
                    (TaskPriority.NORMAL, "N", "Normal"),
                    (TaskPriority.HIGH, "H", "High"),
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    "Delete task", callback_data=cb_data(f"t:del:{task.id}"), style="danger"
                )
            ]
        )
    else:
        rows.append([InlineKeyboardButton("Details", callback_data=cb_data(f"t:v:{task.id}"))])

    return InlineKeyboardMarkup(rows)


def format_task_list(
    title: str,
    page_result: PageResult,
    settings: Settings,
    now_ts: int,
    *,
    empty_message: str,
    kind: str = "tasks",
) -> str:
    if page_result.total == 0:
        return f"<b>{esc(title)}</b>\n\n<blockquote>{esc(empty_message)}</blockquote>"

    is_archive = kind == "archive"
    count_word = "completed" if is_archive else "total"
    page_meta = (
        f"{page_result.total} {count_word} · Page {page_result.page}/{page_result.total_pages}"
        if page_result.total_pages > 1
        else f"{page_result.total} {count_word}"
    )
    header = f"<b>{esc(title)}</b>\n{page_meta}"

    entries: list[str] = []
    for task in page_result.items:
        icon = _STATUS_ICONS[task.status]
        short_title = truncate_plain(task.title, 65)

        if is_archive:
            if task.completed_at_utc is not None:
                comp_time = tg_time(task.completed_at_utc, settings, short=True, fmt="DT")
                if task.completed_by is not None:
                    who = esc(
                        format_member_plain(
                            page_result.members.get(task.completed_by),
                            task.completed_by,
                            include_username=False,
                        )
                    )
                    meta_line = f"Completed {comp_time} by {who}"
                else:
                    meta_line = f"Completed {comp_time}"
            elif task.assigned_to is not None:
                who = esc(
                    format_member_plain(
                        page_result.members.get(task.assigned_to),
                        task.assigned_to,
                        include_username=False,
                    )
                )
                meta_line = f"Assigned to {who}"
            else:
                meta_line = "Completed"
            entries.append(f"{icon} <b>{task.id}.</b> {esc(short_title)}\n    {meta_line}")
            continue

        prio = _PRIORITY_BADGES[task.priority]
        overdue = (
            " · ⚠️ Overdue"
            if task.status != TaskStatus.DONE
            and task.due_at_utc is not None
            and task.due_at_utc < now_ts
            else ""
        )

        meta: list[str] = []
        if task.assigned_to is not None:
            meta.append(
                esc(
                    format_member_plain(page_result.members.get(task.assigned_to), task.assigned_to)
                )
            )
        if task.due_at_utc is not None:
            meta.append(f"Due {tg_time(task.due_at_utc, settings, short=True, fmt='DT')}")
        if not meta:
            meta.append(_STATUS_LABELS[task.status])

        entries.append(
            f"{icon} <b>#{task.id}</b> {esc(short_title)}{prio}{overdue}\n    {' · '.join(meta)}"
        )

    footer = (
        "<i>Use /reopen &lt;id&gt; to restore a task to /tasks</i>"
        if is_archive
        else "<i>Tap a task # below to open · /done &lt;id&gt; to archive</i>"
    )
    return f"{header}\n\n{_wrap_blockquote(entries)}\n\n{footer}"


def _pagination_row(
    prefix: str,
    page: int,
    total_pages: int,
    suffix: str = "",
) -> list[InlineKeyboardButton]:
    if total_pages <= 1:
        return []
    row: list[InlineKeyboardButton] = []
    if page > 1:
        row.append(
            InlineKeyboardButton("← Prev", callback_data=cb_data(f"{prefix}:{page - 1}{suffix}"))
        )
    row.append(InlineKeyboardButton(f"{page}/{total_pages}", callback_data=cb_data("noop")))
    if page < total_pages:
        row.append(
            InlineKeyboardButton("Next →", callback_data=cb_data(f"{prefix}:{page + 1}{suffix}"))
        )
    return row


def task_list_keyboard(
    kind: str,
    page_result: PageResult,
    actor_user_id: int,
) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    if page_result.items and kind != "archive":
        detail_row: list[InlineKeyboardButton] = []
        for task in page_result.items:
            detail_row.append(
                InlineKeyboardButton(f"#{task.id}", callback_data=cb_data(f"t:v:{task.id}"))
            )
            if len(detail_row) == 4:
                rows.append(detail_row)
                detail_row = []
        if detail_row:
            rows.append(detail_row)

    nav = _pagination_row(
        f"pg:{kind}",
        page_result.page,
        page_result.total_pages,
        f":{actor_user_id}",
    )
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows) if rows else None


def assign_picker_keyboard(
    task_id: int,
    members: list[Member],
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for m in members:
        label = truncate_plain(format_member_plain(m, m.user_id), 26)
        pair.append(
            InlineKeyboardButton(label, callback_data=cb_data(f"t:as:{task_id}:{m.user_id}"))
        )
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)

    nav = _pagination_row(f"t:a:{task_id}", page, total_pages)
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton("← Back to task", callback_data=cb_data(f"t:v:{task_id}"))])
    return InlineKeyboardMarkup(rows)


def format_link_saved(link: Link, *, created: bool, position: int | None = None) -> str:
    num = position if position is not None else link.id
    heading = (
        f"✅ <b>Link #{num} saved</b>" if created else f"ℹ️ <b>Already saved as Link #{num}</b>"
    )
    body = [f'<a href="{esc(link.url)}"><b>{esc(link.title)}</b></a>']
    return (
        f"{heading}\n\n{_wrap_blockquote(body)}\n\n"
        "<i>Visible to this group · /links to view all</i>"
    )


def link_saved_keyboard(link: Link, *, position: int | None = None) -> InlineKeyboardMarkup:
    num = position if position is not None else link.id
    primary_row = [InlineKeyboardButton(f"Open #{num}", url=link.url, style="primary")]
    if 1 <= len(link.url) <= MAX_COPY_TEXT_LEN:
        primary_row.append(
            InlineKeyboardButton("Copy URL", copy_text=CopyTextButton(text=link.url))
        )
    return InlineKeyboardMarkup(
        [
            primary_row,
            [
                InlineKeyboardButton(
                    "Remove link", callback_data=cb_data(f"l:del:{link.id}"), style="danger"
                )
            ],
        ]
    )


def format_links_list(page_result: LinkPageResult) -> str:
    if page_result.total == 0:
        return (
            "<b>Project Links</b>\n"
            "No saved links yet\n\n"
            "<blockquote>Add one with <code>/addlink Title https://example.com</code> "
            "or reply to any URL.</blockquote>"
        )

    page_meta = (
        f"{page_result.total} saved · Page {page_result.page}/{page_result.total_pages}"
        if page_result.total_pages > 1
        else f"{page_result.total} saved"
    )
    header = f"<b>Project Links</b>\n{page_meta}"

    entries: list[str] = []
    for offset_idx, lk in enumerate(page_result.items):
        num = page_result.start_number + offset_idx
        title = truncate_plain(lk.title, 56)
        entries.append(f'<b>{num}.</b> <a href="{esc(lk.url)}"><b>{esc(title)}</b></a>')

    footer = "<i>Tap a link to open · /removelink &lt;n&gt;</i>"
    return f"{header}\n\n{_wrap_blockquote(entries)}\n\n{footer}"


def links_list_keyboard(
    page_result: LinkPageResult,
    actor_user_id: int,
) -> InlineKeyboardMarkup | None:
    nav = _pagination_row(
        "pg:links", page_result.page, page_result.total_pages, f":{actor_user_id}"
    )
    return InlineKeyboardMarkup([nav]) if nav else None


def format_search_results(page_result: SearchPageResult, settings: Settings, now_ts: int) -> str:
    if page_result.total == 0:
        return (
            f"<b>Search</b> · <code>{esc(page_result.query)}</code>\n\n"
            "<blockquote>No matching tasks or links found.\n"
            "Try another keyword with <code>/search &lt;query&gt;</code>.</blockquote>"
        )

    header = (
        f"<b>Search</b> · <code>{esc(page_result.query)}</code>\n"
        f"{page_result.total} found · Page {page_result.page}/{page_result.total_pages}"
    )
    entries: list[str] = []
    for item in page_result.items:
        if item.kind == "task" and item.task is not None:
            t = item.task
            overdue = (
                " · ⚠️ Overdue"
                if t.status != TaskStatus.DONE
                and t.due_at_utc is not None
                and t.due_at_utc < now_ts
                else ""
            )
            entries.append(
                f"{_STATUS_ICONS[t.status]} <b>Task #{t.id}</b> — {esc(truncate_plain(t.title, 65))}\n"
                f"    {_STATUS_LABELS[t.status]}{overdue}"
            )
        elif item.kind == "link" and item.link is not None:
            lk = item.link
            entries.append(
                f'<b>Link #{lk.id}</b> — <a href="{esc(lk.url)}"><b>{esc(truncate_plain(lk.title, 65))}</b></a>'
            )
    return f"{header}\n\n{_wrap_blockquote(entries)}"


def search_results_keyboard(
    page_result: SearchPageResult,
    search_token: str,
) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    task_btns: list[InlineKeyboardButton] = []
    link_btns: list[InlineKeyboardButton] = []

    for item in page_result.items:
        if item.kind == "task":
            task_btns.append(
                InlineKeyboardButton(f"Task #{item.id}", callback_data=cb_data(f"t:v:{item.id}"))
            )
            if len(task_btns) == 3:
                rows.append(task_btns)
                task_btns = []
        elif item.kind == "link" and item.link is not None:
            link_btns.append(
                InlineKeyboardButton(
                    truncate_plain(f"#{item.id} {item.title}", 24),
                    url=item.link.url,
                )
            )
            if len(link_btns) == 2:
                rows.append(link_btns)
                link_btns = []

    if task_btns:
        rows.append(task_btns)
    if link_btns:
        rows.append(link_btns)

    nav = _pagination_row(f"sp:{search_token}", page_result.page, page_result.total_pages)
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows) if rows else None


def format_members_list(
    members: list[Member],
    total: int,
    page: int,
    total_pages: int,
) -> str:
    if total == 0:
        return (
            "<b>Known Group Members</b>\n"
            "No members registered yet\n\n"
            "<blockquote>Ask team members to run <code>/whoami</code> once so tasks can be assigned to them.</blockquote>"
        )
    header = f"<b>Known Group Members</b>\n{total} known · Page {page}/{total_pages}"
    entries = []
    for m in members:
        uname = f" @{esc(m.username)}" if m.username else ""
        entries.append(f"• <b>{esc(m.display_name)}</b>{uname} · <code>{m.user_id}</code>")
    footer = "<i>Observed bot participants only (not a full Telegram group roster).</i>"
    return f"{header}\n\n{_wrap_blockquote(entries)}\n\n{footer}"


def members_list_keyboard(
    page: int,
    total_pages: int,
    actor_user_id: int,
) -> InlineKeyboardMarkup | None:
    nav = _pagination_row("pg:members", page, total_pages, f":{actor_user_id}")
    return InlineKeyboardMarkup([nav]) if nav else None


def format_reminders_list(
    page_result: ReminderPageResult,
    settings: Settings,
    *,
    is_admin_view: bool,
) -> str:
    scope_note = "all group reminders" if is_admin_view else "your reminders"
    if page_result.total == 0:
        return (
            f"<b>Upcoming Reminders</b>\n{scope_note}\n\n"
            "<blockquote>No pending reminders.\n"
            "Try <code>/remindme 1h30m Check chart</code> or <code>/remind &lt;task_id&gt; 1h30m</code>.</blockquote>"
        )
    header = (
        f"<b>Upcoming Reminders</b>\n"
        f"{scope_note} · {page_result.total} total · Page {page_result.page}/{page_result.total_pages}"
    )
    entries: list[str] = []
    for rem, task in page_result.items:
        when_html = tg_time(rem.due_at_utc, settings)
        if rem.task_id is None:
            item_label = esc(truncate_plain(rem.note or "Reminder", 60))
        elif task is not None:
            item_label = f"Task #{rem.task_id}: {esc(truncate_plain(task.title, 55))}"
        else:
            item_label = f"Task #{rem.task_id}"
        entries.append(f"<b>Reminder #{rem.id}</b> — {when_html}\n    {item_label}")
    footer = "<i>Use /cancelreminder &lt;id&gt; to cancel</i>"
    return f"{header}\n\n{_wrap_blockquote(entries)}\n\n{footer}"


def reminders_list_keyboard(
    page_result: ReminderPageResult,
    actor_user_id: int,
) -> InlineKeyboardMarkup | None:
    nav = _pagination_row(
        "pg:reminders",
        page_result.page,
        page_result.total_pages,
        f":{actor_user_id}",
    )
    return InlineKeyboardMarkup([nav]) if nav else None


def confirm_delete_keyboard(
    token: str,
    *,
    confirm_label: str = "Delete",
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    confirm_label, callback_data=cb_data(f"cf:y:{token}"), style="danger"
                )
            ],
            [InlineKeyboardButton("Cancel", callback_data=cb_data(f"cf:n:{token}"))],
        ]
    )


def format_search_item_ref(item: SearchResult) -> str:
    return f"Task #{item.id}" if item.kind == "task" else f"Link #{item.id}"
