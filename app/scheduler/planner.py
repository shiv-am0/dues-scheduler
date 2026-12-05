"""PLANNER: turns obligations (rules) into occurrences + notification_jobs (rows).

Rolling-horizon materialisation. We never create a timer per reminder and never
generate "forever". Each obligation keeps a cursor, next_due_date = first month
not yet materialised. Anything due within `horizon_days` is materialised and the
cursor moves forward; a periodic sweep keeps the window rolling. So pending rows
stay bounded (~1-2 months per obligation) no matter how long a user stays.

Everything is idempotent (unique indexes + ON CONFLICT DO NOTHING), so the sweep
can crash, rerun, or run on N workers at once without creating duplicates."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from app.config import Config
from app.db import Db, Q
from app.domain.ids import uuid7
from app.domain.recurrence import first_due_on_or_after, local_date, next_due_after, plan_reminders

OBLIGATION_WITH_USER = """
    SELECT o.*, u.timezone, u.reminder_time
    FROM obligations o JOIN users u ON u.id = o.user_id
"""


def planning_horizon(now: datetime, cfg: Config) -> date:
    """Computed from the UTC date (+1 day slack for timezones) so the sweep's
    SELECT and materialize() agree on the boundary for every user. If they
    disagreed, a row could be selected but never advanced -> infinite loop."""
    return now.date() + timedelta(days=cfg.planner.horizon_days + 1)


async def materialize(q: Q, ob: dict, now: datetime, cfg: Config) -> tuple[int, date | None]:
    """Materialise all cycles of one obligation from its cursor up to the horizon.
    Returns (occurrences created, new cursor)."""
    horizon = planning_horizon(now, cfg)
    due: date | None = ob["next_due_date"]
    end: date | None = ob["end_date"]
    created = 0

    while due is not None and due <= horizon:
        if end and due > end:
            due = None
            break
        occ = await q.fetchrow(
            """INSERT INTO occurrences (id, obligation_id, user_id, due_date, amount_minor, created_at, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (obligation_id, due_date) WHERE status <> 'cancelled' DO NOTHING
               RETURNING id""",
            (uuid7(), ob["id"], ob["user_id"], due, ob["amount_minor"], now, now),
        )
        if occ:
            created += 1
            reminders = plan_reminders(
                due_date=due, remind_days_before=ob["remind_days_before"], reminder_time=ob["reminder_time"],
                tz_name=ob["timezone"], user_id=str(ob["user_id"]),
                jitter_window_minutes=cfg.jitter_window_minutes, now=now,
            )
            if reminders:  # one round trip for all reminders of this occurrence
                await q.execute(
                    """INSERT INTO notification_jobs (id, occurrence_id, user_id, kind, fire_at, created_at, updated_at)
                       SELECT t.id, %s, %s, t.kind, t.fire_at, %s, %s
                       FROM unnest(%s::uuid[], %s::text[], %s::timestamptz[]) AS t(id, kind, fire_at)
                       ON CONFLICT (occurrence_id, kind) DO NOTHING""",
                    (occ["id"], ob["user_id"], now, now,
                     [uuid7() for _ in reminders], [r.kind for r in reminders], [r.fire_at for r in reminders]),
                )
        due = next_due_after(due, ob["due_day"])

    if due and end and due > end:
        due = None
    await q.execute("UPDATE obligations SET next_due_date = %s WHERE id = %s", (due, ob["id"]))
    return created, due


async def replan(q: Q, obligation_id, now: datetime, cfg: Config, cancel_all: bool = False) -> date | None:
    """Re-plan after edit / pause / resume / delete / timezone change.

    Cancel the not-yet-paid future (and its pending jobs), reset the cursor and
    materialise again from the new rules. Paid/skipped history is untouched.
    cancel_all=True also cancels past-due unpaid cycles (delete & pause: the user
    explicitly doesn't want to hear about this obligation any more)."""
    ob = await q.fetchrow(OBLIGATION_WITH_USER + " WHERE o.id = %s FOR UPDATE OF o", (obligation_id,))
    if not ob:
        return None
    today = local_date(now, ob["timezone"])

    await q.execute(
        """WITH cancelled AS (
             UPDATE occurrences SET status = 'cancelled', updated_at = %(now)s
             WHERE obligation_id = %(id)s AND status = 'upcoming'
               AND (%(from)s::date IS NULL OR due_date >= %(from)s::date)
             RETURNING id
           )
           UPDATE notification_jobs SET status = 'cancelled', updated_at = %(now)s
           WHERE occurrence_id IN (SELECT id FROM cancelled) AND status = 'scheduled'""",
        {"id": ob["id"], "from": None if cancel_all else today, "now": now},
    )

    if ob["status"] != "active" or ob["deleted_at"]:
        await q.execute("UPDATE obligations SET next_due_date = NULL WHERE id = %s", (ob["id"],))
        return None
    ob["next_due_date"] = first_due_on_or_after(max(ob["start_date"], today), ob["due_day"])
    _, cursor = await materialize(q, ob, now, cfg)
    return cursor


async def run_planner_sweep(db: Db, now: datetime, cfg: Config) -> int:
    """Periodic sweep. Claims obligations whose cursor fell inside the horizon in
    batches with FOR UPDATE SKIP LOCKED: N workers share the load with no leader
    and no coordination. Short transactions (one per batch) keep locks brief."""
    horizon = planning_horizon(now, cfg)
    total = 0
    while True:
        async with db.tx() as q:
            rows = await q.fetch(
                OBLIGATION_WITH_USER + """
                WHERE o.deleted_at IS NULL AND o.status = 'active' AND o.next_due_date <= %s
                ORDER BY o.next_due_date
                LIMIT %s
                FOR UPDATE OF o SKIP LOCKED""",
                (horizon, cfg.planner.batch_size),
            )
            for ob in rows:
                total += (await materialize(q, ob, now, cfg))[0]
        if len(rows) < cfg.planner.batch_size:
            return total
