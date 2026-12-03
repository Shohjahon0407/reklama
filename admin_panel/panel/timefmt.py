"""Times: the databases store naive UTC text, the panel shows Tashkent time (UTC+5, no DST)."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone

try:
    from zoneinfo import ZoneInfo

    TASHKENT = ZoneInfo("Asia/Tashkent")
except Exception:  # no tz database on this machine
    TASHKENT = timezone(timedelta(hours=5), "UZT")

# For grouping by Tashkent calendar day inside SQLite.
SQL_LOCAL_OFFSET = "+5 hours"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_db_time(value) -> datetime | None:
    """'2026-12-01 18:17:41.339564' (naive UTC) or an ISO string with offset -> aware UTC."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def db_time(dt: datetime) -> str:
    """Aware datetime -> the text form the databases use, so it compares correctly in SQL."""
    return dt.astimezone(timezone.utc).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S.%f")


def local(dt: datetime | None) -> datetime | None:
    return dt.astimezone(TASHKENT) if dt is not None else None


def fmt(dt: datetime | None, seconds: bool = False) -> str:
    if dt is None:
        return "—"
    return local(dt).strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


def fmt_time(dt: datetime | None) -> str:
    return local(dt).strftime("%H:%M:%S") if dt is not None else "—"


def ago(dt: datetime | None, now: datetime | None = None) -> str:
    if dt is None:
        return "—"
    secs = int(((now or utcnow()) - dt).total_seconds())
    if secs < 5:
        return "hozirgina"
    if secs < 60:
        return f"{secs} s oldin"
    mins = secs // 60
    if mins < 60:
        return f"{mins} daq oldin"
    hours = mins // 60
    if hours < 24:
        rest = mins % 60
        return f"{hours} soat {rest} daq oldin" if rest else f"{hours} soat oldin"
    days = hours // 24
    return f"{days} kun oldin"


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    s = int(round(seconds))
    if s < 60:
        return f"{s} s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m} daq {s} s" if s else f"{m} daq"
    h, m = divmod(m, 60)
    return f"{h} soat {m} daq"


def day_start_utc(day: date) -> datetime:
    """Tashkent midnight of `day`, in UTC."""
    return datetime.combine(day, time.min, tzinfo=TASHKENT).astimezone(timezone.utc)


def today_start_utc(now: datetime | None = None) -> datetime:
    return day_start_utc(local(now or utcnow()).date())
