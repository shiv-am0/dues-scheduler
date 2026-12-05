"""CRUD for obligations (the user's recurring salaries / bills).

Every write that affects WHEN or WHETHER reminders fire runs the planner in the
same transaction. So the API response already reflects the new schedule
(next_due_date, upcoming occurrences), and there's no window where the DB says
"paused" while reminders are still queued."""

from __future__ import annotations

from app.api.schemas import CreateObligation, ListObligationsQuery, UpdateObligation, validate_obligation_rules
from app.db import Conn, Q
from app.domain import errors
from app.domain.ids import uuid7
from app.domain.recurrence import first_due_on_or_after, local_date
from app.scheduler.planner import materialize, replan
from app.services.common import Deps, obligation_json
from app.services.idempotency import with_idempotency

# Fields whose change requires re-planning future reminders.
SCHEDULE_FIELDS = {"amount_minor", "due_day", "remind_days_before", "start_date", "end_date", "status"}
EDITABLE = ["kind", "category", "payee_name", "amount_minor", "currency", "due_day", "remind_days_before",
            "start_date", "end_date", "notes", "status"]


async def _load_owned(q: Q, user_id: str, ob_id, for_update: bool = False) -> dict:
    row = await q.fetchrow(
        "SELECT * FROM obligations WHERE id = %s AND user_id = %s AND deleted_at IS NULL"
        + (" FOR UPDATE" if for_update else ""), (ob_id, user_id))
    if not row:
        raise errors.not_found("Obligation")
    return row


async def create_obligation(deps: Deps, user_id: str, body: CreateObligation, idempotency_key: str | None):
    now = deps.clock()
    data = body.model_dump()

    async def create(q: Conn):
        # One query to load the user AND serialise concurrent creates for them
        # (so the per-user limit below can't be raced past).
        user = await q.fetchrow("SELECT * FROM users WHERE id = %s FOR UPDATE", (user_id,))
        if not user:
            raise errors.unauthenticated()
        today = local_date(now, user["timezone"])
        data["start_date"] = data["start_date"] or today
        validate_obligation_rules(data)

        count = (await q.fetchrow("SELECT count(*) AS n FROM obligations WHERE user_id = %s AND deleted_at IS NULL",
                                  (user_id,)))["n"]
        if count >= deps.cfg.max_obligations_per_user:
            raise errors.business_rule("LIMIT_EXCEEDED",
                                       f"A user can have at most {deps.cfg.max_obligations_per_user} obligations")

        ob = await q.fetchrow(
            """INSERT INTO obligations (id, user_id, kind, category, payee_name, amount_minor, currency, due_day,
                   remind_days_before, start_date, end_date, notes, next_due_date, created_at, updated_at)
               VALUES (%(id)s, %(user_id)s, %(kind)s, %(category)s, %(payee_name)s, %(amount_minor)s, %(currency)s,
                   %(due_day)s, %(remind_days_before)s, %(start_date)s, %(end_date)s, %(notes)s, %(next_due)s,
                   %(now)s, %(now)s)
               RETURNING *""",
            {**data, "id": uuid7(), "user_id": user_id, "now": now,
             "next_due": first_due_on_or_after(max(data["start_date"], today), data["due_day"])})
        # Plan the first cycle(s) right away: the user sees the next reminder immediately.
        _, ob["next_due_date"] = await materialize(
            q, {**ob, "timezone": user["timezone"], "reminder_time": user["reminder_time"]}, now, deps.cfg)
        return 201, obligation_json(ob)

    return await with_idempotency(deps.db, user_id, idempotency_key, body.model_dump(mode="json"), create)


async def list_obligations(deps: Deps, user_id: str, query: ListObligationsQuery) -> dict:
    """Keyset (cursor) pagination on the UUIDv7 id: O(limit) at any depth and
    stable while rows are inserted (OFFSET is neither)."""
    where, params = ["user_id = %(uid)s", "deleted_at IS NULL"], {"uid": user_id, "lim": query.limit + 1}
    if query.kind:
        where.append("kind = %(kind)s"); params["kind"] = query.kind
    if query.status:
        where.append("status = %(status)s"); params["status"] = query.status
    if query.cursor:
        where.append("id > %(cursor)s"); params["cursor"] = query.cursor
    rows = await deps.db.fetch(f"SELECT * FROM obligations WHERE {' AND '.join(where)} ORDER BY id LIMIT %(lim)s",
                               params)
    page = rows[: query.limit]
    return {"data": [obligation_json(r) for r in page],
            "next_cursor": str(page[-1]["id"]) if len(rows) > query.limit else None}


async def get_obligation(deps: Deps, user_id: str, ob_id) -> dict:
    return obligation_json(await _load_owned(deps.db, user_id, ob_id))


async def update_obligation(deps: Deps, user_id: str, ob_id, patch: UpdateObligation, if_match: int | None) -> dict:
    now = deps.clock()
    changes = patch.model_dump(exclude_unset=True)
    async with deps.db.tx() as q:
        cur = await _load_owned(q, user_id, ob_id, for_update=True)
        # Optimistic concurrency: two devices editing the same item -> the second
        # gets 409 instead of silently overwriting the first.
        if if_match is not None and if_match != cur["version"]:
            raise errors.version_conflict(cur["version"])

        merged = {**cur, **changes}
        validate_obligation_rules(merged)
        row = await q.fetchrow(
            f"""UPDATE obligations SET {', '.join(f'{f} = %({f})s' for f in EDITABLE)},
                       version = version + 1, updated_at = %(now)s
                WHERE id = %(id)s RETURNING *""",
            {**merged, "now": now})

        if any(f in changes and changes[f] != cur[f] for f in SCHEDULE_FIELDS):
            # Pausing cancels everything still unpaid (incl. overdue); other edits only the future.
            row["next_due_date"] = await replan(q, ob_id, now, deps.cfg, cancel_all=merged["status"] == "paused")
        return obligation_json(row)


async def delete_obligation(deps: Deps, user_id: str, ob_id) -> None:
    """Soft delete: paid history stays queryable; all pending reminders are cancelled."""
    now = deps.clock()
    async with deps.db.tx() as q:
        await _load_owned(q, user_id, ob_id, for_update=True)
        await q.execute("UPDATE obligations SET deleted_at = %s, updated_at = %s WHERE id = %s", (now, now, ob_id))
        await replan(q, ob_id, now, deps.cfg, cancel_all=True)
