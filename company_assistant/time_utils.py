from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

Clock = Callable[[], datetime]

_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DATETIME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?:(Z|[+-]\d{2}:\d{2}))?$")
_TIME_ONLY_RE = re.compile(r"^(\d{2}):(\d{2})$")
_RELATIVE_RE = re.compile(r"^in\s+(\d+)\s*([mhd])$", re.IGNORECASE)

_MAX_RELATIVE_DAYS = 365


class TimeParseError(ValueError):
    """Raised when a user-provided date, time, or relative duration is invalid."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_epoch(dt: datetime) -> int:
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return int(dt.astimezone(UTC).timestamp())


def from_epoch(ts_utc: int, tz: ZoneInfo) -> datetime:
    return datetime.fromtimestamp(ts_utc, tz=UTC).astimezone(tz)


def format_local(ts_utc: int, tz: ZoneInfo, tz_name: str) -> str:
    local = from_epoch(ts_utc, tz)
    return f"{local.strftime('%d %b %Y, %H:%M')} ({tz_name})"


def format_local_short(ts_utc: int, tz: ZoneInfo, tz_name: str) -> str:
    local = from_epoch(ts_utc, tz)
    return f"{local.strftime('%d %b, %H:%M')} ({tz_name})"


def _parse_explicit_offset(offset_str: str) -> timezone:
    if offset_str == "Z":
        return UTC
    sign = 1 if offset_str[0] == "+" else -1
    hours = int(offset_str[1:3])
    minutes = int(offset_str[4:6])
    if hours > 23 or minutes > 59:
        raise TimeParseError(f"Invalid UTC offset {offset_str!r}.")
    return timezone(timedelta(hours=sign * hours, minutes=sign * minutes))


def localize_strict(naive: datetime, tz: ZoneInfo, tz_name: str) -> datetime:
    """Attach timezone while rejecting nonexistent (DST gap) and ambiguous (DST fold) local times."""
    dt0 = naive.replace(tzinfo=tz, fold=0)
    dt1 = naive.replace(tzinfo=tz, fold=1)

    roundtrip = dt0.astimezone(UTC).astimezone(tz)
    if roundtrip.replace(tzinfo=None) != naive:
        raise TimeParseError(
            f"The local time {naive.strftime('%Y-%m-%d %H:%M')} does not exist in {tz_name} "
            f"(daylight saving transition gap). Choose another time."
        )

    if dt0.utcoffset() != dt1.utcoffset():
        raise TimeParseError(
            f"The local time {naive.strftime('%Y-%m-%d %H:%M')} is ambiguous in {tz_name} "
            f"(daylight saving fall-back). Disambiguate with an explicit offset, e.g. "
            f"{naive.strftime('%Y-%m-%d %H:%M')}{dt0.strftime('%z')[:3]}:{dt0.strftime('%z')[3:]}."
        )
    return dt0


def _build_date(year: int, month: int, day: int) -> date:
    try:
        return date(year, month, day)
    except ValueError as exc:
        raise TimeParseError(f"Invalid calendar date: {year:04d}-{month:02d}-{day:02d}.") from exc


def _build_time(hour: int, minute: int) -> time:
    try:
        return time(hour, minute)
    except ValueError as exc:
        raise TimeParseError(f"Invalid 24-hour time: {hour:02d}:{minute:02d}.") from exc


def parse_deadline(raw: str, tz: ZoneInfo, tz_name: str) -> int:
    """Parse `YYYY-MM-DD` (defaults to 23:59 local) or `YYYY-MM-DD HH:MM[±HH:MM]` into UTC epoch."""
    text = " ".join(raw.strip().split())
    if not text:
        raise TimeParseError("Missing deadline. Use YYYY-MM-DD or YYYY-MM-DD HH:MM.")

    m_date = _DATE_RE.match(text)
    if m_date:
        d = _build_date(int(m_date[1]), int(m_date[2]), int(m_date[3]))
        aware = localize_strict(datetime.combine(d, time(23, 59)), tz, tz_name)
        return to_epoch(aware)

    m_dt = _DATETIME_RE.match(text)
    if m_dt:
        d = _build_date(int(m_dt[1]), int(m_dt[2]), int(m_dt[3]))
        t = _build_time(int(m_dt[4]), int(m_dt[5]))
        naive = datetime.combine(d, t)
        if m_dt[6]:
            aware = naive.replace(tzinfo=_parse_explicit_offset(m_dt[6]))
        else:
            aware = localize_strict(naive, tz, tz_name)
        return to_epoch(aware)

    raise TimeParseError("Invalid deadline format. Use YYYY-MM-DD or YYYY-MM-DD HH:MM (24-hour).")


def parse_reminder_time(
    raw: str,
    now_utc: datetime,
    tz: ZoneInfo,
    tz_name: str,
) -> int:
    """Parse relative (`in 30m`), time-only (`18:00`), or absolute (`YYYY-MM-DD HH:MM`) reminder time."""
    text = " ".join(raw.strip().split())
    if not text:
        raise TimeParseError(
            "Missing reminder time. Use `YYYY-MM-DD HH:MM`, `HH:MM`, or `in 30m` / `in 2h` / `in 1d`."
        )

    now_epoch = to_epoch(now_utc)

    m_rel = _RELATIVE_RE.match(text)
    if m_rel:
        amount = int(m_rel[1])
        unit = m_rel[2].lower()
        if amount < 1:
            raise TimeParseError("Relative reminder duration must be at least 1.")
        if unit == "m":
            delta = timedelta(minutes=amount)
        elif unit == "h":
            delta = timedelta(hours=amount)
        else:
            delta = timedelta(days=amount)
        if delta > timedelta(days=_MAX_RELATIVE_DAYS):
            raise TimeParseError(
                f"Reminders cannot be scheduled more than {_MAX_RELATIVE_DAYS} days ahead."
            )
        return to_epoch(now_utc + delta)

    m_time = _TIME_ONLY_RE.match(text)
    if m_time:
        t = _build_time(int(m_time[1]), int(m_time[2]))
        now_local = now_utc.astimezone(tz)
        candidate_date = now_local.date()
        candidate_naive = datetime.combine(candidate_date, t)
        # Try today first; if today's wall-clock is already <= now_local, roll over to tomorrow.
        if candidate_naive <= now_local.replace(tzinfo=None):
            candidate_date = candidate_date + timedelta(days=1)
            candidate_naive = datetime.combine(candidate_date, t)
        aware = localize_strict(candidate_naive, tz, tz_name)
        due_epoch = to_epoch(aware)
        if due_epoch <= now_epoch:
            candidate_date = candidate_date + timedelta(days=1)
            aware = localize_strict(datetime.combine(candidate_date, t), tz, tz_name)
            due_epoch = to_epoch(aware)
        return due_epoch

    # Absolute date or datetime (same strict parser as deadline, but must be strictly in the future)
    due_epoch = parse_deadline(text, tz, tz_name)
    if due_epoch <= now_epoch:
        raise TimeParseError(
            f"Reminder time must be in the future (current time: {format_local(now_epoch, tz, tz_name)})."
        )
    return due_epoch
