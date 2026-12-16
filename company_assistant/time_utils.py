from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

Clock = Callable[[], datetime]

_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DATETIME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?:(Z|[+-]\d{2}:\d{2}))?$")
_TIME_ONLY_RE = re.compile(r"^(\d{2}):(\d{2})$")
_RELATIVE_RE = re.compile(r"^(?:in\s+)?((?:\d+\s*[dhm]\s*)+)$", re.IGNORECASE)
_DURATION_TOKEN_RE = re.compile(r"^(?:\d+[dhm])+$", re.IGNORECASE)
_DURATION_PART_RE = re.compile(r"(\d+)\s*([dhm])", re.IGNORECASE)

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


def is_duration_token(token: str) -> bool:
    """Return True if token looks like a `d`/`h`/`m` duration (e.g. `45m`, `1h30m`, `2d4h`)."""
    return bool(_DURATION_TOKEN_RE.match(token.strip()))


def parse_duration(raw: str) -> timedelta:
    """Parse single or compound `d`/`h`/`m` durations such as `45m`, `1d`, `1h30m`, `in 2d4h`."""
    text = " ".join(raw.strip().split())
    m_rel = _RELATIVE_RE.match(text)
    if not m_rel:
        raise TimeParseError(
            f"Invalid duration {raw!r}. Supported units: d, h, m (e.g. 45m, 2h, 1d, 1h30m, 2d4h)."
        )

    totals = {"d": 0, "h": 0, "m": 0}
    seen: set[str] = set()
    for part_match in _DURATION_PART_RE.finditer(m_rel[1]):
        amount = int(part_match[1])
        unit = part_match[2].lower()
        if unit in seen:
            raise TimeParseError(
                f"Duplicate unit {unit!r} in duration {raw!r}. Combine it into one value (e.g. 1h30m)."
            )
        seen.add(unit)
        totals[unit] = amount

    delta = timedelta(days=totals["d"], hours=totals["h"], minutes=totals["m"])
    if delta < timedelta(minutes=1):
        raise TimeParseError("Reminder duration must be at least 1 minute (e.g. 1m, 30m, 1h).")
    if delta > timedelta(days=_MAX_RELATIVE_DAYS):
        raise TimeParseError(
            f"Reminders cannot be scheduled more than {_MAX_RELATIVE_DAYS} days ahead."
        )
    return delta


def split_quick_reminder_args(raw: str) -> tuple[str, str] | None:
    """Split `<when> [message]` from quick reminder arguments.

    Supports `<duration> [msg]` (`1h30m`, `2d4h`, `45m`, `1d`), `in <duration> [msg]`,
    `HH:MM [msg]`, and `YYYY-MM-DD HH:MM [msg]`. Returns None if no time expression leads.
    """
    text = raw.strip()
    if not text:
        return None
    parts = text.split(maxsplit=1)
    first = parts[0]
    rest = parts[1].strip() if len(parts) > 1 else ""

    if first.lower() == "in":
        if not rest:
            return None
        sub = rest.split(maxsplit=1)
        if not is_duration_token(sub[0]):
            return None
        return sub[0], (sub[1].strip() if len(sub) > 1 else "")

    if is_duration_token(first) or _TIME_ONLY_RE.match(first):
        return first, rest

    if _DATE_RE.match(first) and rest:
        sub = rest.split(maxsplit=1)
        if _TIME_ONLY_RE.match(sub[0]) or _DATETIME_RE.match(f"{first} {sub[0]}"):
            return f"{first} {sub[0]}", (sub[1].strip() if len(sub) > 1 else "")

    return None


def parse_reminder_time(
    raw: str,
    now_utc: datetime,
    tz: ZoneInfo,
    tz_name: str,
) -> int:
    """Parse relative (`1h30m`, `in 30m`), time-only (`18:00`), or absolute (`YYYY-MM-DD HH:MM`) time."""
    text = " ".join(raw.strip().split())
    if not text:
        raise TimeParseError(
            "Missing reminder time. Use `1h30m`, `2d4h`, `45m`, `1d`, `HH:MM`, or `YYYY-MM-DD HH:MM`."
        )

    now_epoch = to_epoch(now_utc)

    if _RELATIVE_RE.match(text):
        delta = parse_duration(text)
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
