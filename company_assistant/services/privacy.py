from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from company_assistant.config import Settings
from company_assistant.db import Database
from company_assistant.time_utils import Clock, to_epoch, utc_now


@dataclass(frozen=True, slots=True)
class PurgeStats:
    purged_tasks: int
    purged_links: int
    pruned_updates: int
    pruned_pending_actions: int


@dataclass(frozen=True, slots=True)
class ErasureStats:
    members_deleted: int
    tasks_unassigned: int
    tasks_creator_cleared: int
    tasks_completed_by_cleared: int
    tasks_redacted: int
    links_creator_cleared: int
    links_redacted: int
    reminders_canceled: int
    reminders_creator_cleared: int
    audit_actor_cleared: int
    pending_actions_deleted: int


def build_privacy_summary(settings: Settings) -> str:
    """Render concise /privacy notice shown in the approved company group."""
    details = "\n".join(
        [
            "• <b>What is stored:</b> Tasks, saved project links, task reminders, known member IDs/names/usernames from explicit bot interactions, and minimal action audit records.",
            "• <b>What is NOT collected:</b> Ordinary group chat messages, private DMs, contacts, attachments, or message history. Bot privacy mode stays enabled.",
            "• <b>No AI / third parties:</b> No data is sent to any LLM or external productivity SaaS. Stored URLs are never fetched by the bot.",
            "• <b>Group visibility:</b> Tasks, links, and reminders are shared inside this company group. Do not store passwords or secrets here.",
            f"• <b>Retention:</b> Active records stay until deleted. Soft-deleted tasks/links are purged after {settings.soft_delete_purge_days} days; update deduplication keys are pruned after {settings.processed_updates_retention_days} days.",
            "• <b>Export &amp; erasure:</b> Contact a configured workspace admin to request an admin-CLI data export or personal-data redaction/erasure. Local erasure does not automatically delete past messages already sent in Telegram.",
            "• Full policy template: see <code>PRIVACY.md</code> in the bot repository.",
        ]
    )
    return (
        "<b>Company Assistant — Data &amp; Privacy Notice</b>\n"
        "<i>Workspace-only bot · No AI · Group privacy mode enabled</i>\n\n"
        f"<blockquote expandable>{details}</blockquote>"
    )


class PrivacyService:
    def __init__(self, db: Database, settings: Settings, *, clock: Clock = utc_now) -> None:
        self._db = db
        self._settings = settings
        self._clock = clock

    def _now_ts(self) -> int:
        return to_epoch(self._clock())

    async def purge_expired(
        self,
        *,
        soft_delete_days: int | None = None,
        processed_updates_days: int | None = None,
    ) -> PurgeStats:
        """Permanently purge soft-deleted records past retention and prune expired metadata."""
        now_ts = self._now_ts()
        sd_days = (
            soft_delete_days
            if soft_delete_days is not None
            else self._settings.soft_delete_purge_days
        )
        pu_days = (
            processed_updates_days
            if processed_updates_days is not None
            else self._settings.processed_updates_retention_days
        )
        sd_cutoff = now_ts - sd_days * 86400
        pu_cutoff = now_ts - pu_days * 86400

        async with self._db.transaction() as conn:
            cur_tasks = await conn.execute(
                "DELETE FROM tasks WHERE deleted_at_utc IS NOT NULL AND deleted_at_utc <= ?",
                (sd_cutoff,),
            )
            cur_links = await conn.execute(
                "DELETE FROM links WHERE deleted_at_utc IS NOT NULL AND deleted_at_utc <= ?",
                (sd_cutoff,),
            )
            cur_upd = await conn.execute(
                "DELETE FROM processed_updates WHERE created_at_utc <= ?",
                (pu_cutoff,),
            )
            cur_pa = await conn.execute(
                "DELETE FROM pending_actions WHERE expires_at_utc <= ? OR consumed_at_utc IS NOT NULL",
                (now_ts,),
            )
        return PurgeStats(
            purged_tasks=cur_tasks.rowcount,
            purged_links=cur_links.rowcount,
            pruned_updates=cur_upd.rowcount,
            pruned_pending_actions=cur_pa.rowcount,
        )

    async def export_user_data(self, chat_id: int, user_id: int) -> dict[str, Any]:
        """Admin-CLI-only scoped export of all stored records associated with user_id in chat_id."""
        conn = self._db.conn

        mem_cur = await conn.execute(
            "SELECT * FROM members WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        mem_row = await mem_cur.fetchone()

        tasks_cur = await conn.execute(
            """
            SELECT id, title, description, status, priority, created_by, assigned_to,
                   due_at_utc, created_at_utc, updated_at_utc, completed_at_utc,
                   completed_by, deleted_at_utc
            FROM tasks
            WHERE chat_id = ? AND (created_by = ? OR assigned_to = ? OR completed_by = ?)
            ORDER BY id ASC
            """,
            (chat_id, user_id, user_id, user_id),
        )
        links_cur = await conn.execute(
            """
            SELECT id, title, url, created_by, created_at_utc, deleted_at_utc
            FROM links
            WHERE chat_id = ? AND created_by = ?
            ORDER BY id ASC
            """,
            (chat_id, user_id),
        )
        rem_cur = await conn.execute(
            """
            SELECT id, task_id, note, created_by, due_at_utc, status, created_at_utc, sent_at_utc
            FROM reminders
            WHERE chat_id = ? AND created_by = ?
            ORDER BY id ASC
            """,
            (chat_id, user_id),
        )
        audit_cur = await conn.execute(
            """
            SELECT id, action, object_type, object_id, metadata, occurred_at_utc
            FROM audit_events
            WHERE chat_id = ? AND actor_user_id = ?
            ORDER BY id ASC
            """,
            (chat_id, user_id),
        )

        return {
            "exported_at_utc": self._now_ts(),
            "chat_id": chat_id,
            "user_id": user_id,
            "member_profile": dict(mem_row) if mem_row is not None else None,
            "tasks": [dict(r) for r in await tasks_cur.fetchall()],
            "links": [dict(r) for r in await links_cur.fetchall()],
            "reminders": [dict(r) for r in await rem_cur.fetchall()],
            "audit_events": [dict(r) for r in await audit_cur.fetchall()],
        }

    async def erase_user_data(
        self,
        chat_id: int,
        user_id: int,
        *,
        confirmed: bool = False,
        redact_authored: bool = False,
    ) -> ErasureStats:
        """Admin-CLI-only confirmed personal data erasure/redaction for user_id in chat_id."""
        if not confirmed:
            raise ValueError(
                "Personal data erasure refused without explicit confirmation (--confirm-erase)."
            )

        now_ts = self._now_ts()
        async with self._db.transaction() as conn:
            c_mem = await conn.execute(
                "DELETE FROM members WHERE chat_id = ? AND user_id = ?",
                (chat_id, user_id),
            )
            c_unassign = await conn.execute(
                "UPDATE tasks SET assigned_to = NULL, updated_at_utc = ? WHERE chat_id = ? AND assigned_to = ?",
                (now_ts, chat_id, user_id),
            )
            c_completed = await conn.execute(
                "UPDATE tasks SET completed_by = NULL WHERE chat_id = ? AND completed_by = ?",
                (chat_id, user_id),
            )

            tasks_redacted = 0
            links_redacted = 0
            if redact_authored:
                c_tr = await conn.execute(
                    """
                    UPDATE tasks
                    SET title = '[Redacted]', description = '', search_text = '[redacted]',
                        updated_at_utc = ?
                    WHERE chat_id = ? AND created_by = ?
                    """,
                    (now_ts, chat_id, user_id),
                )
                tasks_redacted = c_tr.rowcount
                c_lr = await conn.execute(
                    """
                    UPDATE links
                    SET title = '[Redacted]', deleted_at_utc = COALESCE(deleted_at_utc, ?),
                        search_text = '[redacted]'
                    WHERE chat_id = ? AND created_by = ?
                    """,
                    (now_ts, chat_id, user_id),
                )
                links_redacted = c_lr.rowcount

            c_task_creator = await conn.execute(
                "UPDATE tasks SET created_by = NULL WHERE chat_id = ? AND created_by = ?",
                (chat_id, user_id),
            )
            c_link_creator = await conn.execute(
                "UPDATE links SET created_by = NULL WHERE chat_id = ? AND created_by = ?",
                (chat_id, user_id),
            )
            c_rem_cancel = await conn.execute(
                """
                UPDATE reminders
                SET status = 'CANCELED', claim_expires_at_utc = NULL
                WHERE chat_id = ? AND created_by = ? AND status IN ('PENDING', 'SENDING')
                """,
                (chat_id, user_id),
            )
            if redact_authored:
                await conn.execute(
                    """
                    UPDATE reminders
                    SET note = '[Redacted]'
                    WHERE chat_id = ? AND created_by = ? AND note IS NOT NULL
                    """,
                    (chat_id, user_id),
                )
            c_rem_creator = await conn.execute(
                "UPDATE reminders SET created_by = NULL WHERE chat_id = ? AND created_by = ?",
                (chat_id, user_id),
            )
            c_audit = await conn.execute(
                "UPDATE audit_events SET actor_user_id = NULL WHERE chat_id = ? AND actor_user_id = ?",
                (chat_id, user_id),
            )
            c_pa = await conn.execute(
                "DELETE FROM pending_actions WHERE chat_id = ? AND actor_user_id = ?",
                (chat_id, user_id),
            )
            await self._db.record_audit(
                conn,
                chat_id=chat_id,
                actor_user_id=None,
                action="privacy_erasure",
                object_type="user",
                object_id=None,
                metadata=f'{{"redact_authored":{str(redact_authored).lower()}}}',
                occurred_at_utc=now_ts,
            )

        return ErasureStats(
            members_deleted=c_mem.rowcount,
            tasks_unassigned=c_unassign.rowcount,
            tasks_creator_cleared=c_task_creator.rowcount,
            tasks_completed_by_cleared=c_completed.rowcount,
            tasks_redacted=tasks_redacted,
            links_creator_cleared=c_link_creator.rowcount,
            links_redacted=links_redacted,
            reminders_canceled=c_rem_cancel.rowcount,
            reminders_creator_cleared=c_rem_creator.rowcount,
            audit_actor_cleared=c_audit.rowcount,
            pending_actions_deleted=c_pa.rowcount,
        )
