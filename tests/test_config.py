from __future__ import annotations

import logging
from pathlib import Path

import pytest

from company_assistant.config import (
    ConfigError,
    TokenRedactingFilter,
    load_settings,
    sanitize_secret,
)

FAKE_TOKEN = "123456789:TEST_TOKEN_SECRET_VALUE_ABCDEF"


def _base_env(tmp_path: Path) -> dict[str, str]:
    return {
        "BOT_TOKEN": FAKE_TOKEN,
        "ALLOWED_CHAT_ID": "-1001234567890",
        "ADMIN_USER_IDS": "111, 222",
        "BOT_TIMEZONE": "Asia/Dhaka",
        "DATABASE_PATH": str(tmp_path / "assistant.sqlite3"),
        "PAGE_SIZE": "8",
        "REMINDER_POLL_SECONDS": "30",
        "ENABLE_DAILY_DIGEST": "false",
        "DAILY_DIGEST_TIME": "09:00",
        "LOG_LEVEL": "INFO",
    }


def test_load_settings_valid_and_repr_redacts_token(tmp_path: Path) -> None:
    settings = load_settings(_base_env(tmp_path))
    assert settings.allowed_chat_id == -1001234567890
    assert settings.admin_user_ids == frozenset({111, 222})
    assert settings.timezone_name == "Asia/Dhaka"
    assert settings.page_size == 8
    assert settings.enable_daily_digest is False
    assert FAKE_TOKEN not in repr(settings)
    assert "[REDACTED]" in repr(settings)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("BOT_TOKEN", ""),
        ("BOT_TOKEN", "not-a-token"),
        ("ALLOWED_CHAT_ID", ""),
        ("ALLOWED_CHAT_ID", "abc"),
        ("ALLOWED_CHAT_ID", "12345"),  # positive chat ID is private chat, not a group
        ("ALLOWED_CHAT_ID", "0"),
        ("ADMIN_USER_IDS", ""),
        ("ADMIN_USER_IDS", "alice"),
        ("ADMIN_USER_IDS", "-5"),
        ("BOT_TIMEZONE", "Mars/Olympus_Mons"),
        ("PAGE_SIZE", "0"),
        ("PAGE_SIZE", "99"),
        ("REMINDER_POLL_SECONDS", "0"),
        ("DAILY_DIGEST_TIME", "25:99"),
        ("ENABLE_DAILY_DIGEST", "maybe"),
        ("LOG_LEVEL", "VERBOSE"),
        ("BACKUP_INTERVAL_HOURS", "-1"),
        ("BACKUP_INTERVAL_HOURS", "500"),
        ("BACKUP_RETENTION_COUNT", "0"),
    ],
)
def test_load_settings_fails_closed_on_invalid_values(tmp_path: Path, key: str, value: str) -> None:
    env = _base_env(tmp_path)
    env[key] = value
    with pytest.raises(ConfigError):
        load_settings(env)


def test_load_settings_optional_modes(tmp_path: Path) -> None:
    # Discovery mode requires token only, not group/admin IDs.
    s_disc = load_settings(
        {"BOT_TOKEN": FAKE_TOKEN, "DATABASE_PATH": str(tmp_path / "x.sqlite3")},
        require_bot_token=True,
        require_group_config=False,
    )
    assert s_disc.bot_token == FAKE_TOKEN
    assert s_disc.allowed_chat_id == 0

    # Local backup/privacy CLI does not require bot token or group config.
    s_cli = load_settings(
        {"DATABASE_PATH": str(tmp_path / "x.sqlite3")},
        require_bot_token=False,
        require_group_config=False,
    )
    assert s_cli.bot_token == ""


def test_secret_sanitization_and_log_filter() -> None:
    url = f"https://api.telegram.org/bot{FAKE_TOKEN}/sendMessage"
    sanitized = sanitize_secret(f"Request failed for {url} token={FAKE_TOKEN}", FAKE_TOKEN)
    assert FAKE_TOKEN not in sanitized
    assert "[REDACTED_TOKEN]" in sanitized

    # Even without explicit token arg, regex redacts Bot API URLs and raw tokens.
    auto_sanitized = sanitize_secret(
        "GET https://api.telegram.org/bot99887766:AAbbCCddEEffGGhhIIjjKKllMM/getMe"
    )
    assert "99887766:AAbbCCddEEffGGhhIIjjKKllMM" not in auto_sanitized
    assert "bot[REDACTED_TOKEN]" in auto_sanitized

    filt = TokenRedactingFilter(FAKE_TOKEN)
    record = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Failed calling %s",
        args=(url,),
        exc_info=None,
    )
    assert filt.filter(record) is True
    assert FAKE_TOKEN not in record.getMessage()


def test_railway_volume_defaults_and_railway_toml_schema() -> None:
    import tomllib

    # When RAILWAY_VOLUME_MOUNT_PATH is set and DATABASE_PATH/BACKUP_DIR are omitted,
    # both default inside the persistent volume mount automatically.
    settings = load_settings(
        {
            "BOT_TOKEN": FAKE_TOKEN,
            "ALLOWED_CHAT_ID": "-1001234567890",
            "ADMIN_USER_IDS": "1495582632",
            "RAILWAY_VOLUME_MOUNT_PATH": "/data",
        }
    )
    assert settings.database_path == Path("/data/assistant.sqlite3")
    assert settings.backup_dir == Path("/data/backups")
    assert settings.backup_interval_hours == 24
    assert settings.backup_retention_count == 7

    # Validate railway.toml parses cleanly and enforces single zero-overlap worker settings.
    railway_toml = Path(__file__).resolve().parent.parent / "railway.toml"
    parsed = tomllib.loads(railway_toml.read_text(encoding="utf-8"))
    assert parsed["build"]["builder"] == "DOCKERFILE"
    assert parsed["build"]["dockerfilePath"] == "Dockerfile"
    assert parsed["deploy"]["numReplicas"] == 1
    assert parsed["deploy"]["restartPolicyType"] == "ON_FAILURE"
    assert parsed["deploy"]["overlapSeconds"] == 0
    assert parsed["deploy"]["drainingSeconds"] == 20
    assert "healthcheckPath" not in parsed["deploy"]
