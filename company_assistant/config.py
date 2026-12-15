from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import dotenv_values

_BOT_URL_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}")
_RAW_TOKEN_RE = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_VALID_LOG_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


def sanitize_secret(text: str, token: str | None = None) -> str:
    """Redact bot tokens and Telegram Bot API token URLs from text."""
    if not text:
        return text
    cleaned = text
    if token:
        cleaned = cleaned.replace(token, "[REDACTED_TOKEN]")
    cleaned = _BOT_URL_TOKEN_RE.sub("bot[REDACTED_TOKEN]", cleaned)
    cleaned = _RAW_TOKEN_RE.sub("[REDACTED_TOKEN]", cleaned)
    return cleaned


class TokenRedactingFilter(logging.Filter):
    """Logging filter that strips Telegram bot tokens from log output."""

    def __init__(self, token: str | None = None) -> None:
        super().__init__()
        self._token = token or None

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = sanitize_secret(record.msg, self._token)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    k: sanitize_secret(v, self._token) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    sanitize_secret(a, self._token) if isinstance(a, str) else a
                    for a in record.args
                )
        if record.exc_text:
            record.exc_text = sanitize_secret(record.exc_text, self._token)
        if record.exc_info and record.exc_info[1] is not None:
            # Render exc_text safely with redaction so the formatter doesn't expose raw URLs.
            formatter = logging.Formatter()
            record.exc_text = sanitize_secret(
                formatter.formatException(record.exc_info), self._token
            )
            record.exc_info = None
        return True


def configure_logging(level_name: str = "INFO", token: str | None = None) -> None:
    """Configure application logging with secret redaction and quiet HTTP clients."""
    level = getattr(logging, level_name.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)

    # Replace existing StreamHandlers installed by us to avoid duplicate lines on re-init.
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        root.addHandler(handler)

    redactor = TokenRedactingFilter(token)
    for handler in root.handlers:
        handler.filters = [f for f in handler.filters if not isinstance(f, TokenRedactingFilter)]
        handler.addFilter(redactor)

    # Prevent httpx/httpcore/PTB request layers from logging full Bot API URLs containing tokens.
    for noisy in ("httpx", "httpcore", "telegram.request", "telegram.ext.Updater"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _parse_bool(raw: str, default: bool) -> bool:
    val = raw.strip().lower()
    if not val:
        return default
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"Invalid boolean value: {raw!r}")


def _parse_int(
    name: str, raw: str, *, min_value: int | None = None, max_value: int | None = None
) -> int:
    try:
        val = int(raw.strip())
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if min_value is not None and val < min_value:
        raise ConfigError(f"{name} must be >= {min_value}, got {val}")
    if max_value is not None and val > max_value:
        raise ConfigError(f"{name} must be <= {max_value}, got {val}")
    return val


def _parse_admin_ids(raw: str) -> frozenset[int]:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        return frozenset()
    ids: set[int] = set()
    for part in parts:
        uid = _parse_int("ADMIN_USER_IDS entry", part, min_value=1)
        ids.add(uid)
    return frozenset(ids)


@dataclass(frozen=True, slots=True)
class Settings:
    bot_token: str = field(repr=False)
    allowed_chat_id: int
    admin_user_ids: frozenset[int]
    timezone_name: str
    tz: ZoneInfo
    database_path: Path
    page_size: int = 8
    reminder_poll_seconds: int = 30
    enable_daily_digest: bool = False
    daily_digest_time: str = "09:00"
    log_level: str = "INFO"
    soft_delete_purge_days: int = 30
    processed_updates_retention_days: int = 7
    backup_dir: Path | None = None
    backup_interval_hours: int = 24
    backup_retention_count: int = 7

    def __repr__(self) -> str:
        return (
            f"Settings(bot_token='[REDACTED]', allowed_chat_id={self.allowed_chat_id}, "
            f"admin_user_ids={sorted(self.admin_user_ids)}, timezone_name={self.timezone_name!r}, "
            f"database_path={str(self.database_path)!r}, page_size={self.page_size})"
        )


def _merge_env(env: Mapping[str, str] | None, env_file: Path | None) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env is None:
        if env_file is not None and env_file.exists():
            for k, v in dotenv_values(env_file).items():
                if v is not None:
                    merged[k] = v
        merged.update(os.environ)
    else:
        merged.update(env)
    return merged


def load_settings(
    env: Mapping[str, str] | None = None,
    *,
    env_file: Path | None = Path(".env"),
    require_bot_token: bool = True,
    require_group_config: bool = True,
) -> Settings:
    """Load and validate application settings, failing closed on invalid values."""
    values = _merge_env(env, env_file)

    bot_token = values.get("BOT_TOKEN", "").strip()
    if require_bot_token:
        if not bot_token:
            raise ConfigError(
                "BOT_TOKEN is required. Obtain one from @BotFather and place it in .env."
            )
        if ":" not in bot_token or len(bot_token) < 20:
            raise ConfigError("BOT_TOKEN does not match expected Telegram Bot API token format.")

    raw_chat = values.get("ALLOWED_CHAT_ID", "").strip()
    if raw_chat:
        allowed_chat_id = _parse_int("ALLOWED_CHAT_ID", raw_chat)
        if allowed_chat_id >= 0:
            raise ConfigError(
                "ALLOWED_CHAT_ID must be a negative Telegram group/supergroup ID "
                "(positive IDs are private user chats). Run `python -m company_assistant discover` in your group."
            )
    elif require_group_config:
        raise ConfigError(
            "ALLOWED_CHAT_ID is required in normal mode. "
            "Run `python -m company_assistant discover` in your group to find it."
        )
    else:
        allowed_chat_id = 0

    admin_ids = _parse_admin_ids(values.get("ADMIN_USER_IDS", ""))
    if require_group_config and not admin_ids:
        raise ConfigError(
            "ADMIN_USER_IDS must contain at least one positive numeric Telegram user ID."
        )

    tz_name = values.get("BOT_TIMEZONE", "Asia/Dhaka").strip() or "Asia/Dhaka"
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(
            f"Invalid BOT_TIMEZONE {tz_name!r}. Use a valid IANA timezone such as 'Asia/Dhaka' or 'UTC'."
        ) from exc

    railway_mount = values.get("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    default_db = (
        str(Path(railway_mount) / "assistant.sqlite3")
        if railway_mount
        else "./data/assistant.sqlite3"
    )
    db_raw = values.get("DATABASE_PATH", "").strip() or default_db
    database_path = Path(db_raw)

    page_size = _parse_int(
        "PAGE_SIZE", values.get("PAGE_SIZE", "8") or "8", min_value=1, max_value=25
    )
    reminder_poll_seconds = _parse_int(
        "REMINDER_POLL_SECONDS",
        values.get("REMINDER_POLL_SECONDS", "30") or "30",
        min_value=1,
        max_value=3600,
    )
    enable_daily_digest = _parse_bool(values.get("ENABLE_DAILY_DIGEST", "false"), False)
    daily_digest_time = (values.get("DAILY_DIGEST_TIME", "09:00") or "09:00").strip()
    if not _HHMM_RE.match(daily_digest_time):
        raise ConfigError(f"DAILY_DIGEST_TIME must be HH:MM (24-hour), got {daily_digest_time!r}")

    log_level = (values.get("LOG_LEVEL", "INFO") or "INFO").strip().upper()
    if log_level not in _VALID_LOG_LEVELS:
        raise ConfigError(
            f"LOG_LEVEL must be one of {sorted(_VALID_LOG_LEVELS)}, got {log_level!r}"
        )

    soft_delete_purge_days = _parse_int(
        "SOFT_DELETE_PURGE_DAYS",
        values.get("SOFT_DELETE_PURGE_DAYS", "30") or "30",
        min_value=1,
        max_value=3650,
    )
    processed_updates_retention_days = _parse_int(
        "PROCESSED_UPDATES_RETENTION_DAYS",
        values.get("PROCESSED_UPDATES_RETENTION_DAYS", "7") or "7",
        min_value=1,
        max_value=365,
    )
    backup_dir_raw = values.get("BACKUP_DIR", "").strip()
    if not backup_dir_raw and railway_mount:
        backup_dir_raw = str(Path(railway_mount) / "backups")
    backup_dir = Path(backup_dir_raw) if backup_dir_raw else None
    backup_interval_hours = _parse_int(
        "BACKUP_INTERVAL_HOURS",
        values.get("BACKUP_INTERVAL_HOURS", "24") or "24",
        min_value=0,
        max_value=168,
    )
    backup_retention_count = _parse_int(
        "BACKUP_RETENTION_COUNT",
        values.get("BACKUP_RETENTION_COUNT", "7") or "7",
        min_value=1,
        max_value=90,
    )

    return Settings(
        bot_token=bot_token,
        allowed_chat_id=allowed_chat_id,
        admin_user_ids=admin_ids,
        timezone_name=tz_name,
        tz=tz,
        database_path=database_path,
        page_size=page_size,
        reminder_poll_seconds=reminder_poll_seconds,
        enable_daily_digest=enable_daily_digest,
        daily_digest_time=daily_digest_time,
        log_level=log_level,
        soft_delete_purge_days=soft_delete_purge_days,
        processed_updates_retention_days=processed_updates_retention_days,
        backup_dir=backup_dir,
        backup_interval_hours=backup_interval_hours,
        backup_retention_count=backup_retention_count,
    )
