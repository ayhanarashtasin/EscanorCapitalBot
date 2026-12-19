from __future__ import annotations

import html
from dataclasses import dataclass

from telegram import BotCommand


@dataclass(frozen=True, slots=True)
class CommandSpec:
    name: str
    description: str
    usage: str
    category: str  # "Tasks", "Links & Search", "Reminders", "Team & Info"
    mandatory: bool = True


# Single source of truth for BotCommand menu registration, CommandHandler wiring, and /help.
# Note: /chatid is discovery-only and intentionally excluded from normal workspace commands.
COMMAND_REGISTRY: tuple[CommandSpec, ...] = (
    # --- 12 Mandatory Commands ---
    CommandSpec(
        "todo",
        "Add a new task (alias for /task)",
        "/todo <text> (or reply with /todo)",
        "Tasks",
        mandatory=False,
    ),
    CommandSpec(
        "task",
        "Create a new task (or reply to a message)",
        "/task <text> (or reply with /task)",
        "Tasks",
        mandatory=True,
    ),
    CommandSpec(
        "tasks",
        "List active tasks in numbered sequence",
        "/tasks [page]",
        "Tasks",
        mandatory=True,
    ),
    CommandSpec(
        "removetask",
        "Remove an active task by number and shift the rest up",
        "/removetask <number>",
        "Tasks",
        mandatory=False,
    ),
    CommandSpec(
        "cleartasks",
        "Clear active tasks and move them to /archive",
        "/cleartasks",
        "Tasks",
        mandatory=False,
    ),
    CommandSpec(
        "archive",
        "Show completed (archived) tasks",
        "/archive [page]",
        "Tasks",
        mandatory=False,
    ),
    CommandSpec(
        "assign",
        "Assign a task to a group member",
        "/assign <id> <@user|user_id> (or reply with /assign <id>)",
        "Tasks",
        mandatory=True,
    ),
    CommandSpec(
        "mytasks",
        "Show tasks assigned to you",
        "/mytasks [page]",
        "Tasks",
        mandatory=True,
    ),
    CommandSpec(
        "done",
        "Complete a task and move it to /archive",
        "/done <number>",
        "Tasks",
        mandatory=True,
    ),
    CommandSpec(
        "pending",
        "Show open and in-progress tasks",
        "/pending [page]",
        "Tasks",
        mandatory=True,
    ),
    CommandSpec(
        "deadline",
        "Set a task deadline",
        "/deadline <id> <YYYY-MM-DD [HH:MM]>",
        "Tasks",
        mandatory=True,
    ),
    CommandSpec(
        "addlink",
        "Append a project URL to the bottom of /links",
        "/addlink [title] <https://...> (or reply with /addlink [title])",
        "Links & Search",
        mandatory=False,
    ),
    CommandSpec(
        "removelink",
        "Remove a link by list number and shift the rest up",
        "/removelink <number>",
        "Links & Search",
        mandatory=False,
    ),
    CommandSpec(
        "link",
        "Save a project URL (alias for /addlink)",
        "/link [title] <https://...> (or reply with /link [title])",
        "Links & Search",
        mandatory=True,
    ),
    CommandSpec(
        "links",
        "List all saved project links in numbered sequence",
        "/links",
        "Links & Search",
        mandatory=True,
    ),
    CommandSpec(
        "search",
        "Search tasks and saved links",
        "/search <query> [--page N]",
        "Links & Search",
        mandatory=True,
    ),
    CommandSpec(
        "remind",
        "Schedule a task or quick reminder",
        "/remind <id|1h30m> <when|message>",
        "Reminders",
        mandatory=True,
    ),
    CommandSpec(
        "remindme",
        "Set a quick reminder (e.g. /remindme 1h30m Check chart)",
        "/remindme <1h30m|2d|45m> <message> (or reply)",
        "Reminders",
        mandatory=False,
    ),
    CommandSpec(
        "help",
        "Show commands, syntax, and permissions",
        "/help",
        "Team & Info",
        mandatory=True,
    ),
    # --- 12 Auxiliary Commands ---
    CommandSpec(
        "start",
        "Show welcome guide in the company group",
        "/start",
        "Team & Info",
        mandatory=False,
    ),
    CommandSpec(
        "whoami",
        "Show your Telegram ID and register yourself",
        "/whoami",
        "Team & Info",
        mandatory=False,
    ),
    CommandSpec(
        "members",
        "List known group members",
        "/members [page]",
        "Team & Info",
        mandatory=False,
    ),
    CommandSpec(
        "inprogress",
        "Mark an open task as in progress",
        "/inprogress <id>",
        "Tasks",
        mandatory=False,
    ),
    CommandSpec(
        "reopen",
        "Reopen a completed task",
        "/reopen <id>",
        "Tasks",
        mandatory=False,
    ),
    CommandSpec(
        "edit",
        "Update a task's title/description",
        "/edit <id> <new text>",
        "Tasks",
        mandatory=False,
    ),
    CommandSpec(
        "priority",
        "Set task priority (low, normal, high)",
        "/priority <id> <low|normal|high>",
        "Tasks",
        mandatory=False,
    ),
    CommandSpec(
        "delete",
        "Soft-delete a task (with confirmation)",
        "/delete <id>",
        "Tasks",
        mandatory=False,
    ),
    CommandSpec(
        "unlink",
        "Soft-delete a saved link (with confirmation)",
        "/unlink <id>",
        "Links & Search",
        mandatory=False,
    ),
    CommandSpec(
        "reminders",
        "List upcoming reminders you can manage",
        "/reminders [page]",
        "Reminders",
        mandatory=False,
    ),
    CommandSpec(
        "cancelreminder",
        "Cancel an upcoming reminder",
        "/cancelreminder <reminder_id>",
        "Reminders",
        mandatory=False,
    ),
    CommandSpec(
        "privacy",
        "View stored data and privacy policy",
        "/privacy",
        "Team & Info",
        mandatory=False,
    ),
)

COMMAND_NAMES: frozenset[str] = frozenset(spec.name for spec in COMMAND_REGISTRY)
MANDATORY_COMMAND_NAMES: frozenset[str] = frozenset(
    spec.name for spec in COMMAND_REGISTRY if spec.mandatory
)


def build_bot_commands() -> list[BotCommand]:
    """Return BotCommand entries for Telegram's set_my_commands API."""
    return [
        BotCommand(command=spec.name, description=spec.description) for spec in COMMAND_REGISTRY
    ]


def build_help_text(bot_username: str | None = None) -> str:
    """Render clean, categorized HTML help directly from COMMAND_REGISTRY so help never drifts."""
    mention = f"@{html.escape(bot_username)}" if bot_username else "@BotUsername"
    sections: list[str] = [
        "<b>Company Assistant — Commands</b>\n<i>Tap any section below to expand syntax and details.</i>"
    ]

    categories = ("Tasks", "Links & Search", "Reminders", "Team & Info")
    for category in categories:
        entries = [
            f"• <code>{html.escape(spec.usage)}</code> — {html.escape(spec.description)}"
            for spec in COMMAND_REGISTRY
            if spec.category == category
        ]
        if entries:
            sections.append(
                f"<b>{html.escape(category)}</b>\n<blockquote expandable>"
                + "\n".join(entries)
                + "</blockquote>"
            )

    tips = "\n".join(
        [
            f"• Multi-bot group tip: use <code>/todo{mention} ...</code> or pick from the <code>/</code> menu.",
            f"• Reply to any message with <code>/todo{mention}</code>, <code>/assign 1</code>, or <code>/addlink Title</code>.",
            "• New members: run <code>/whoami</code> once so tasks can be assigned to you.",
            "• Permissions: creator/admin manages tasks &amp; links; assignee can start, complete, reopen, and set reminders.",
        ]
    )
    sections.append(f"<b>Quick Tips</b>\n<blockquote expandable>{tips}</blockquote>")
    return "\n\n".join(sections)
