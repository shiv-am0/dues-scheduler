"""Idempotency-Key for POSTs (Stripe-style).

Mobile clients retry on timeouts. Without this, a retry after a lost response
creates a duplicate obligation and the user gets two reminders for one cook.

The key row is written in the SAME transaction as the side effect, so "created
but key not saved" can't happen. Two concurrent requests with the same key: one
commits, the other hits the primary-key violation, rolls back, and replays the
winner's stored response."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Awaitable, Callable

from psycopg import errors as pg_errors
from psycopg.types.json import Jsonb

from app.db import Conn, Db
from app.domain import errors

Response = tuple[int, Any]


async def with_idempotency(db: Db, user_id: str, key: str | None, request_body: Any,
                           fn: Callable[[Conn], Awaitable[Response]]) -> Response:
    if not key:
        async with db.tx() as q:
            return await fn(q)
    if len(key) > 255:
        raise errors.validation([{"path": "Idempotency-Key", "message": "max 255 chars"}])

    digest = hashlib.sha256(json.dumps(request_body, sort_keys=True, default=str).encode()).hexdigest()

    async def replay() -> Response | None:
        row = await db.fetchrow(
            "SELECT request_hash, response_status, response_body FROM idempotency_keys WHERE user_id = %s AND key = %s",
            (user_id, key))
        if not row:
            return None
        if row["request_hash"] != digest:
            raise errors.idempotency_mismatch()
        return row["response_status"], row["response_body"]

    if (hit := await replay()) is not None:
        return hit
    try:
        async with db.tx() as q:
            status, body = await fn(q)
            await q.execute(
                """INSERT INTO idempotency_keys (user_id, key, request_hash, response_status, response_body)
                   VALUES (%s, %s, %s, %s, %s)""",
                (user_id, key, digest, status, Jsonb(json.loads(json.dumps(body, default=str)))))
            return status, body
    except pg_errors.UniqueViolation:
        if (winner := await replay()) is not None:  # a concurrent twin won the race
            return winner
        raise
