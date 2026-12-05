"""Pure date math for monthly recurrences. No I/O -> trivially unit-testable.

The hard parts are calendar + timezone math: "the 31st" in February, and
"09:00 in the user's timezone" across DST changes. Never add fixed offsets."""

from __future__ import annotations

import calendar
import zlib
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@lru_cache(maxsize=1024)
def tz(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def is_valid_timezone(name: str) -> bool:
    try:
        tz(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def due_date_in_month(year: int, month: int, due_day: int) -> date:
    """due_day 29/30/31 clamps to the month's last day."""
    return date(year, month, min(due_day, calendar.monthrange(year, month)[1]))


def _add_month(year: int, month: int) -> tuple[int, int]:
    return (year + 1, 1) if month == 12 else (year, month + 1)


def first_due_on_or_after(d: date, due_day: int) -> date:
    candidate = due_date_in_month(d.year, d.month, due_day)
    if candidate >= d:
        return candidate
    return due_date_in_month(*_add_month(d.year, d.month), due_day)


def next_due_after(prev_due: date, due_day: int) -> date:
    """Due date in the month after prev_due, computed from (year, month) and the
    ORIGINAL due_day, not by adding a month to the previous date. So the 31st goes
    Jan 31 -> Feb 28 -> Mar 31 instead of getting stuck on the 28th forever."""
    return due_date_in_month(*_add_month(prev_due.year, prev_due.month), due_day)


def local_date(now: datetime, tz_name: str) -> date:
    """The user's calendar date at instant `now`."""
    return now.astimezone(tz(tz_name)).date()


def zoned_to_utc(d: date, hhmm: str, tz_name: str) -> datetime:
    """Local wall-clock time -> UTC instant. fold=0 resolves DST gaps forward and
    overlaps to the earlier instant (same as most calendar apps)."""
    h, m = map(int, hhmm.split(":"))
    return datetime.combine(d, time(h, m), tzinfo=tz(tz_name)).astimezone(timezone.utc)


def jitter(user_id: str, window_minutes: int) -> timedelta:
    """Deterministic per-user offset in whole minutes (0..window-1).

    Most users keep the default 09:00 and most salaries/rent fall on the 1st, so
    without this, millions of reminders would fire in the same second. Hashing
    the user id spreads them while keeping each user's reminder at the same
    minute every month (predictable UX)."""
    if window_minutes <= 0:
        return timedelta(0)
    return timedelta(minutes=zlib.crc32(user_id.encode()) % window_minutes)


@dataclass(frozen=True)
class PlannedReminder:
    kind: str          # before_3d | due_day | overdue
    fire_at: datetime  # UTC


def plan_reminders(*, due_date: date, remind_days_before: list[int], reminder_time: str, tz_name: str,
                   user_id: str, jitter_window_minutes: int, now: datetime) -> list[PlannedReminder]:
    """One reminder per offset plus an 'overdue' nudge the day after. Reminders
    already in the past are dropped (an obligation created on the 30th for the
    1st should not instantly fire a stale "due in 3 days")."""
    offset = jitter(user_id, jitter_window_minutes)
    items = [("due_day" if d == 0 else f"before_{d}d", due_date - timedelta(days=d))
             for d in sorted(set(remind_days_before), reverse=True)]
    items.append(("overdue", due_date + timedelta(days=1)))
    planned = [PlannedReminder(kind, zoned_to_utc(day, reminder_time, tz_name) + offset) for kind, day in items]
    return [r for r in planned if r.fire_at > now]
