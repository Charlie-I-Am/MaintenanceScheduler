import os
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    APP_TZ = ZoneInfo((os.environ.get("TZ") or "UTC").lstrip(":"))
except (ZoneInfoNotFoundError, ValueError):
    APP_TZ = ZoneInfo("UTC")


def local_today():
    """Today's date, in the app's configured timezone (TZ env var)."""
    return datetime.now(APP_TZ).date()


def utc_now():
    """Current time, UTC and timezone-aware."""
    return datetime.now(UTC)


def utc_now_naive():
    """Current UTC time without tzinfo. Use for DB columns: SQLite stores
    naive datetimes, and everything in the DB is treated as UTC."""
    return datetime.now(UTC).replace(tzinfo=None)


def to_local(dt, fmt="%b %d, %Y %H:%M"):
    """Format a stored (UTC) datetime in the app's timezone."""
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(APP_TZ).strftime(fmt)


def tz_details():
    """Read-only description of the app's timezone, for the Settings page."""
    now = datetime.now(APP_TZ)
    minutes = int(now.utcoffset().total_seconds() // 60)
    sign = "+" if minutes >= 0 else "-"
    hours, mins = divmod(abs(minutes), 60)
    return {
        "name": getattr(APP_TZ, "key", "UTC"),
        "abbr": now.tzname(),
        "offset": f"UTC{sign}{hours:02d}:{mins:02d}",
        "now": now.strftime("%b %d, %Y %H:%M:%S"),
        "today": now.date().isoformat(),
        "env_value": os.environ.get("TZ"),
    }
