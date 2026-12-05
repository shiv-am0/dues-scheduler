from __future__ import annotations

from psycopg import errors as pg_errors

from app.api.schemas import CreateUser, UpdateUser, validate_user_rules
from app.domain import errors
from app.domain.ids import uuid7
from app.scheduler.planner import replan
from app.services.common import Deps, user_json


async def create_user(deps: Deps, body: CreateUser) -> dict:
    data = body.model_dump()
    validate_user_rules(data)
    now = deps.clock()
    try:
        row = await deps.db.fetchrow(
            """INSERT INTO users (id, name, phone, email, timezone, reminder_time, channels, created_at, updated_at)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
            (uuid7(), data["name"], data["phone"], data["email"], data["timezone"], data["reminder_time"],
             data["channels"], now, now))
    except pg_errors.UniqueViolation:
        raise errors.conflict("PHONE_TAKEN", "An account with this phone already exists")
    return user_json(row)


async def get_user(deps: Deps, user_id: str) -> dict:
    row = await deps.db.fetchrow("SELECT * FROM users WHERE id = %s", (user_id,))
    if not row:
        raise errors.not_found("User")
    return user_json(row)


async def update_user(deps: Deps, user_id: str, patch: UpdateUser) -> dict:
    """Changing timezone or reminder_time moves the fire_at of every pending
    reminder, so the user's obligations are re-planned (bounded: max 50)."""
    now = deps.clock()
    changes = patch.model_dump(exclude_unset=True)
    try:
        async with deps.db.tx() as q:
            cur = await q.fetchrow("SELECT * FROM users WHERE id = %s FOR UPDATE", (user_id,))
            if not cur:
                raise errors.not_found("User")
            new = {**cur, **changes}
            validate_user_rules(new)
            row = await q.fetchrow(
                """UPDATE users SET name = %(name)s, phone = %(phone)s, email = %(email)s, timezone = %(timezone)s,
                          reminder_time = %(reminder_time)s, channels = %(channels)s, updated_at = %(now)s
                   WHERE id = %(id)s RETURNING *""",
                {**new, "now": now})
            if new["timezone"] != cur["timezone"] or new["reminder_time"] != cur["reminder_time"]:
                for ob in await q.fetch("SELECT id FROM obligations WHERE user_id = %s AND deleted_at IS NULL "
                                        "AND status = 'active'", (user_id,)):
                    await replan(q, ob["id"], now, deps.cfg)
            return user_json(row)
    except pg_errors.UniqueViolation:
        raise errors.conflict("PHONE_TAKEN", "An account with this phone already exists")
