"""Occurrences = "this month's cook salary". This is what the home screen shows
and what the user acts on: mark paid / skip / snooze."""

from __future__ import annotations

from datetime import timedelta

from app.api.schemas import ListOccurrencesQuery, MarkPaid, Snooze
from app.domain import errors
from app.domain.ids import uuid7
from app.domain.recurrence import local_date
from app.services.common import Deps, notification_json, occurrence_json

CANCEL_PENDING_JOBS = """UPDATE notification_jobs SET status = 'cancelled', updated_at = %s
                         WHERE occurrence_id = %s AND status = 'scheduled'"""


async def _user_tz(deps: Deps, user_id: str) -> str:
    row = await deps.db.fetchrow("SELECT timezone FROM users WHERE id = %s", (user_id,))
    if not row:
        raise errors.unauthenticated()
    return row["timezone"]


async def list_occurrences(deps: Deps, user_id: str, query: ListOccurrencesQuery) -> dict:
    now = deps.clock()
    tz_name = await _user_tz(deps, user_id)
    today = local_date(now, tz_name)
    # Default window: this month + next ~month, plus anything still unpaid from before (overdue).
    start = query.from_ or today.replace(day=1)
    end = query.to or today + timedelta(days=31)
    if (end - start).days > 366:
        raise errors.validation([{"path": "to", "message": "range must be <= 366 days"}])

    params = {"uid": user_id, "from": start, "to": end, "today": today, "lim": query.limit, "status": query.status}
    status_filter = {
        None: "oc.status <> 'cancelled'",
        "overdue": "oc.status = 'upcoming' AND oc.due_date < %(today)s",
        "upcoming": "oc.status = 'upcoming' AND oc.due_date >= %(today)s",
    }.get(query.status, "oc.status = %(status)s")
    carry_overdue = "" if query.from_ else "OR (oc.status = 'upcoming' AND oc.due_date < %(from)s)"

    rows = await deps.db.fetch(
        f"""SELECT oc.*, ob.kind, ob.category, ob.payee_name, ob.currency
            FROM occurrences oc JOIN obligations ob ON ob.id = oc.obligation_id
            WHERE oc.user_id = %(uid)s AND {status_filter}
              AND (oc.due_date BETWEEN %(from)s AND %(to)s {carry_overdue})
            ORDER BY oc.due_date, oc.id
            LIMIT %(lim)s""",
        params)
    return {"data": [occurrence_json(r, now, tz_name) for r in rows], "from": start.isoformat(), "to": end.isoformat()}


async def _locked_occurrence(q, user_id: str, occ_id) -> dict:
    row = await q.fetchrow(
        """SELECT oc.*, u.timezone FROM occurrences oc JOIN users u ON u.id = oc.user_id
           WHERE oc.id = %s AND oc.user_id = %s FOR UPDATE OF oc""", (occ_id, user_id))
    if not row:
        raise errors.not_found("Occurrence")
    return row


async def mark_paid(deps: Deps, user_id: str, occ_id, body: MarkPaid) -> dict:
    """Idempotent: marking an already-paid occurrence returns 200 with the current
    state (double taps / retries are normal on mobile). Paying a skipped or
    cancelled occurrence is a real conflict -> 409."""
    now = deps.clock()
    async with deps.db.tx() as q:
        oc = await _locked_occurrence(q, user_id, occ_id)
        if oc["status"] == "paid":
            return occurrence_json(oc, now, oc["timezone"])
        if oc["status"] != "upcoming":
            raise errors.conflict("INVALID_STATE", f"Cannot mark a {oc['status']} occurrence as paid")
        paid_at = body.paid_at or now
        if paid_at > now + timedelta(minutes=5):  # small allowance for client clock skew
            raise errors.business_rule("PAID_AT_IN_FUTURE", "paid_at cannot be in the future")

        row = await q.fetchrow(
            """UPDATE occurrences SET status = 'paid', paid_at = %s, paid_amount_minor = %s, updated_at = %s
               WHERE id = %s RETURNING *""",
            (paid_at, body.paid_amount_minor or oc["amount_minor"], now, occ_id))
        await q.execute(CANCEL_PENDING_JOBS, (now, occ_id))  # stop due-day / overdue reminders
        return occurrence_json(row, now, oc["timezone"])


async def skip_occurrence(deps: Deps, user_id: str, occ_id) -> dict:
    """"Cook is on leave this month." Idempotent like mark-paid."""
    now = deps.clock()
    async with deps.db.tx() as q:
        oc = await _locked_occurrence(q, user_id, occ_id)
        if oc["status"] == "skipped":
            return occurrence_json(oc, now, oc["timezone"])
        if oc["status"] != "upcoming":
            raise errors.conflict("INVALID_STATE", f"Cannot skip a {oc['status']} occurrence")
        row = await q.fetchrow("UPDATE occurrences SET status = 'skipped', updated_at = %s WHERE id = %s RETURNING *",
                               (now, occ_id))
        await q.execute(CANCEL_PENDING_JOBS, (now, occ_id))
        return occurrence_json(row, now, oc["timezone"])


async def snooze_occurrence(deps: Deps, user_id: str, occ_id, body: Snooze) -> dict:
    """"Remind me again in N hours" -> one extra job. Re-snoozing moves it
    (upsert on the (occurrence_id, kind) unique key)."""
    now = deps.clock()
    async with deps.db.tx() as q:
        oc = await _locked_occurrence(q, user_id, occ_id)
        if oc["status"] != "upcoming":
            raise errors.conflict("INVALID_STATE", f"Cannot snooze a {oc['status']} occurrence")
        job = await q.fetchrow(
            """INSERT INTO notification_jobs (id, occurrence_id, user_id, kind, fire_at, created_at, updated_at)
               VALUES (%(id)s, %(occ)s, %(uid)s, 'snooze', %(fire)s, %(now)s, %(now)s)
               ON CONFLICT (occurrence_id, kind) DO UPDATE
                 SET fire_at = EXCLUDED.fire_at, status = 'scheduled', attempts = 0, delivered_channels = '{}',
                     locked_until = NULL, updated_at = EXCLUDED.updated_at
               RETURNING *""",
            {"id": uuid7(), "occ": occ_id, "uid": user_id, "fire": now + timedelta(hours=body.hours), "now": now})
        return notification_json(job)


async def list_notifications(deps: Deps, user_id: str, status: str = "sent", limit: int = 50) -> dict:
    """status='sent': reminder history (inbox), newest first.
    status='scheduled': what's coming next, soonest first ("next reminder in 3 days")."""
    order = "j.sent_at DESC" if status == "sent" else "j.fire_at ASC"
    rows = await deps.db.fetch(
        f"""SELECT j.*, oc.due_date, ob.payee_name, ob.category
            FROM notification_jobs j
            JOIN occurrences oc ON oc.id = j.occurrence_id
            JOIN obligations ob ON ob.id = oc.obligation_id
            WHERE j.user_id = %s AND j.status = %s
            ORDER BY {order} LIMIT %s""",
        (user_id, status, limit))
    return {"data": [notification_json(r) for r in rows]}
