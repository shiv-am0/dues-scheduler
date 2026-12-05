from datetime import date, timedelta

from app.domain.messages import format_money
from app.domain.recurrence import (due_date_in_month, first_due_on_or_after, jitter, local_date, next_due_after,
                                   plan_reminders, zoned_to_utc)
from tests.conftest import utc


def test_due_day_31_clamps_and_recovers():
    assert due_date_in_month(2027, 2, 31) == date(2027, 2, 28)
    assert due_date_in_month(2028, 2, 31) == date(2028, 2, 29)  # leap year
    d, seen = date(2027, 1, 31), []
    for _ in range(4):
        seen.append(d)
        d = next_due_after(d, 31)
    assert seen == [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31), date(2027, 4, 30)]  # no drift to 28th


def test_first_due_on_or_after():
    assert first_due_on_or_after(date(2026, 12, 5), 10) == date(2026, 12, 10)
    assert first_due_on_or_after(date(2026, 12, 5), 5) == date(2026, 12, 5)
    assert first_due_on_or_after(date(2026, 12, 5), 1) == date(2027, 1, 1)  # crosses year


def test_zoned_to_utc_ist_and_dst():
    assert zoned_to_utc(date(2027, 1, 1), "09:00", "Asia/Kolkata") == utc("2027-01-01T03:30:00Z")
    # New York is -5 in Jan and -4 in Jul: a fixed offset is wrong half the year.
    assert zoned_to_utc(date(2027, 1, 1), "09:00", "America/New_York") == utc("2027-01-01T14:00:00Z")
    assert zoned_to_utc(date(2027, 7, 1), "09:00", "America/New_York") == utc("2027-07-01T13:00:00Z")
    # 02:30 doesn't exist on DST-start day -> resolved forward.
    assert zoned_to_utc(date(2027, 3, 14), "02:30", "America/New_York") == utc("2027-03-14T07:30:00Z")


def test_local_date():
    now = utc("2026-12-31T20:00:00Z")
    assert local_date(now, "Asia/Kolkata") == date(2027, 1, 1)
    assert local_date(now, "America/New_York") == date(2026, 12, 31)


def test_plan_reminders_drops_past():
    base = dict(due_date=date(2027, 1, 1), remind_days_before=[0, 3], reminder_time="09:00",
                tz_name="Asia/Kolkata", user_id="u", jitter_window_minutes=0)
    all_ = plan_reminders(**base, now=utc("2026-12-01T00:00:00Z"))
    assert [(r.kind, r.fire_at) for r in all_] == [
        ("before_3d", utc("2026-12-29T03:30:00Z")),
        ("due_day", utc("2027-01-01T03:30:00Z")),
        ("overdue", utc("2027-01-02T03:30:00Z")),
    ]
    late = plan_reminders(**base, now=utc("2026-12-30T00:00:00Z"))
    assert [r.kind for r in late] == ["due_day", "overdue"]


def test_jitter_deterministic_and_bounded():
    assert jitter("user-a", 15) == jitter("user-a", 15)
    for uid in "abcdefgh":
        j = jitter(uid, 15)
        assert timedelta(0) <= j < timedelta(minutes=15) and j.seconds % 60 == 0
    assert jitter("x", 0) == timedelta(0)


def test_indian_money_format():
    assert format_money(800000, "INR") == "₹8,000"
    assert format_money(1234567_89, "INR") == "₹12,34,567.89"
    assert format_money(100, "INR") == "₹1"
