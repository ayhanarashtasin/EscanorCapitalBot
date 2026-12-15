from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path

from company_assistant.app import run_bot, run_discovery
from company_assistant.config import ConfigError, configure_logging, load_settings
from company_assistant.db import (
    Database,
    backup_database,
    migrate_group_chat_id,
    restore_database,
)
from company_assistant.services.privacy import PrivacyService


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m company_assistant",
        description="Telegram Company Assistant Bot and local administration CLI.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(".env"),
        help="Path to local .env configuration file (default: .env).",
    )
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("run", help="Run the bot normally with long polling (default).")
    sub.add_parser(
        "discover",
        help="Temporary ID discovery mode: prints Chat ID and User ID for /chatid@<bot> in a group.",
    )

    p_backup = sub.add_parser("backup", help="Create a consistent online SQLite backup.")
    p_backup.add_argument("--out", type=Path, required=True, help="Output backup file path.")
    p_backup.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow overwriting an existing backup file at --out.",
    )

    p_restore = sub.add_parser(
        "restore",
        help="Restore a verified SQLite backup (stop the bot first; requires --confirm-restore).",
    )
    p_restore.add_argument("--from", dest="src", type=Path, required=True, help="Backup file path.")
    p_restore.add_argument(
        "--confirm-restore",
        action="store_true",
        help="Required explicit confirmation to overwrite the target database.",
    )

    p_mig = sub.add_parser(
        "migrate-group",
        help="Explicitly migrate records after a Telegram group upgrades to a supergroup.",
    )
    p_mig.add_argument("--old-chat-id", type=int, required=True, help="Previous group chat ID.")
    p_mig.add_argument("--new-chat-id", type=int, required=True, help="New supergroup chat ID.")
    p_mig.add_argument(
        "--confirm-migrate",
        action="store_true",
        help="Required explicit confirmation (creates a safety backup first).",
    )

    p_priv = sub.add_parser(
        "privacy", help="Admin-operated privacy export, erasure, and purge tools."
    )
    priv_sub = p_priv.add_subparsers(dest="privacy_action", required=True)

    p_exp = priv_sub.add_parser(
        "export", help="Export one user's data for a group (admin CLI only)."
    )
    p_exp.add_argument("--chat-id", type=int, required=True, help="Group chat ID.")
    p_exp.add_argument(
        "--user-id", type=int, required=True, help="Target numeric Telegram user ID."
    )
    p_exp.add_argument("--out", type=Path, default=None, help="Optional JSON output file path.")

    p_erase = priv_sub.add_parser(
        "erase",
        help="Erase/redact one user's personal data (admin CLI only; requires --confirm-erase).",
    )
    p_erase.add_argument("--chat-id", type=int, required=True, help="Group chat ID.")
    p_erase.add_argument(
        "--user-id", type=int, required=True, help="Target numeric Telegram user ID."
    )
    p_erase.add_argument(
        "--redact-authored",
        action="store_true",
        help="Also redact titles/descriptions of tasks and soft-delete/redact links authored by this user.",
    )
    p_erase.add_argument(
        "--confirm-erase",
        action="store_true",
        help="Required explicit confirmation before modifying records.",
    )

    p_purge = priv_sub.add_parser(
        "purge",
        help="Permanently purge soft-deleted records past retention and prune old deduplication keys.",
    )
    p_purge.add_argument("--soft-delete-days", type=int, default=None)
    p_purge.add_argument("--updates-days", type=int, default=None)

    return parser


async def _run_privacy_cli(args: argparse.Namespace) -> int:
    settings = load_settings(
        env_file=args.env_file,
        require_bot_token=False,
        require_group_config=False,
    )
    db = Database(settings.database_path)
    await db.connect()
    try:
        await db.migrate()
        svc = PrivacyService(db, settings)
        if args.privacy_action == "export":
            data = await svc.export_user_data(args.chat_id, args.user_id)
            rendered = json.dumps(data, indent=2, ensure_ascii=False)
            if args.out is not None:
                args.out.parent.mkdir(parents=True, exist_ok=True)
                args.out.write_text(rendered + "\n", encoding="utf-8")
                print(f"Export written to {args.out}")
            else:
                print(rendered)
            return 0

        if args.privacy_action == "erase":
            stats = await svc.erase_user_data(
                args.chat_id,
                args.user_id,
                confirmed=args.confirm_erase,
                redact_authored=args.redact_authored,
            )
            print(json.dumps(asdict(stats), indent=2))
            print(
                "Note: Local database erasure does not delete messages previously sent in Telegram. "
                "Delete prior Telegram messages separately in the group if needed."
            )
            return 0

        if args.privacy_action == "purge":
            stats = await svc.purge_expired(
                soft_delete_days=args.soft_delete_days,
                processed_updates_days=args.updates_days,
            )
            print(json.dumps(asdict(stats), indent=2))
            return 0
    finally:
        await db.close()
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    cmd = args.command or "run"

    try:
        if cmd == "run":
            settings = load_settings(env_file=args.env_file)
            configure_logging(settings.log_level, settings.bot_token)
            run_bot(settings)
            return 0

        if cmd == "discover":
            settings = load_settings(
                env_file=args.env_file,
                require_bot_token=True,
                require_group_config=False,
            )
            configure_logging(settings.log_level, settings.bot_token)
            run_discovery(settings.bot_token)
            return 0

        if cmd == "backup":
            settings = load_settings(
                env_file=args.env_file,
                require_bot_token=False,
                require_group_config=False,
            )
            dest = backup_database(settings.database_path, args.out, overwrite=args.overwrite)
            print(f"Verified SQLite backup created at: {dest}")
            return 0

        if cmd == "restore":
            settings = load_settings(
                env_file=args.env_file,
                require_bot_token=False,
                require_group_config=False,
            )
            pre = restore_database(
                args.src,
                settings.database_path,
                confirmed=args.confirm_restore,
            )
            print(f"Database restored into: {settings.database_path}")
            if pre is not None:
                print(f"Previous database preserved at: {pre}")
            return 0

        if cmd == "migrate-group":
            settings = load_settings(
                env_file=args.env_file,
                require_bot_token=False,
                require_group_config=False,
            )
            bkp = migrate_group_chat_id(
                settings.database_path,
                args.old_chat_id,
                args.new_chat_id,
                confirmed=args.confirm_migrate,
            )
            print(f"Migrated chat_id {args.old_chat_id} -> {args.new_chat_id}.")
            print(f"Pre-migration backup preserved at: {bkp}")
            print(
                f"Next step: update ALLOWED_CHAT_ID={args.new_chat_id} in your .env before restarting."
            )
            return 0

        if cmd == "privacy":
            return asyncio.run(_run_privacy_cli(args))

    except (ConfigError, ValueError, FileNotFoundError, FileExistsError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
