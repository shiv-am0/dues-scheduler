"""DISPATCHER: fires notification_jobs whose time has come.

The table IS the delay queue:
  claim    UPDATE ... WHERE id IN (SELECT ... status='scheduled' AND fire_at<=now
                                   ORDER BY fire_at LIMIT n FOR UPDATE SKIP LOCKED)
           -> N replicas grab disjoint batches; no leader, no double-claim.
  lease    claimed rows get locked_until = now + lease. If the worker dies, the
           lease expires and another worker re-claims the job.
  guard    right before sending, re-check the occurrence is still unpaid and the
           obligation still active. Makes every race with mark-paid/delete/pause
           harmless.
  late     after an outage, reminders more than max_lateness late are dropped
           ("due in 3 days" after the due date is noise, not help).
  retry    transient error -> back to 'scheduled' with fire_at = now + backoff.
           Retries reuse the normal scheduling path; no separate retry queue.
  fencing  the final UPDATE requires status='processing' AND attempts = what we
           claimed, so a slow worker whose lease expired can't overwrite the
           result of the newer attempt.
Delivery is at-least-once; idempotency keys (job id + channel) let providers
dedupe, and delivered_channels prevents re-sending a channel on retry."""

from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.config import Config
from app.db import Db
from app.domain.errors import PermanentDeliveryError
from app.domain.messages import render_message
from app.scheduler.notifier import Notifier, Recipient

log = logging.getLogger("dispatcher")


@dataclass
class TickResult:
    claimed: int = 0
    sent: int = 0
    retried: int = 0
    failed: int = 0
    skipped: int = 0


def backoff(attempt: int) -> timedelta:
    base = min(30 * 2 ** (attempt - 1), 3600)                 # 30s, 1m, 2m, 4m ... cap 1h
    return timedelta(seconds=base * random.uniform(0.8, 1.2))  # +-20% jitter avoids retry stampedes


CLAIM_SQL = """
UPDATE notification_jobs j
SET status = 'processing', attempts = j.attempts + 1, locked_until = %(lease)s, updated_at = %(now)s
FROM (
  SELECT id FROM notification_jobs
  WHERE status = 'scheduled' AND fire_at <= %(now)s
  ORDER BY fire_at
  LIMIT %(limit)s
  FOR UPDATE SKIP LOCKED
) due
WHERE j.id = due.id
RETURNING j.id, j.occurrence_id, j.kind, j.fire_at, j.attempts, j.delivered_channels
"""

# One query for the whole batch's context (instead of one per job).
CONTEXT_SQL = """
SELECT oc.id AS occurrence_id, oc.status AS occ_status, oc.due_date, oc.amount_minor,
       ob.kind AS ob_kind, ob.category, ob.payee_name, ob.currency, ob.status AS ob_status, ob.deleted_at,
       u.id AS user_id, u.name, u.phone, u.email, u.channels
FROM occurrences oc
JOIN obligations ob ON ob.id = oc.obligation_id
JOIN users u ON u.id = oc.user_id
WHERE oc.id = ANY(%s::uuid[])
"""

FINISH_SQL = """
UPDATE notification_jobs
SET status = %(status)s, locked_until = NULL, updated_at = %(now)s,
    last_error = COALESCE(%(error)s, last_error),
    message = COALESCE(%(message)s, message),
    delivered_channels = COALESCE(%(delivered)s::text[], delivered_channels),
    fire_at = COALESCE(%(fire_at)s, fire_at),
    sent_at = CASE WHEN %(status)s::text = 'sent' THEN %(now)s ELSE sent_at END
WHERE id = %(id)s AND status = 'processing' AND attempts = %(attempts)s
"""


async def run_dispatcher_tick(db: Db, notifier: Notifier, now: datetime, cfg: Config) -> TickResult:
    result = TickResult()
    d = cfg.dispatcher

    # 1. Recover jobs whose worker died (lease expired).
    await db.execute(
        """UPDATE notification_jobs SET status = 'scheduled', locked_until = NULL, updated_at = %(now)s
           WHERE status = 'processing' AND locked_until < %(now)s""",
        {"now": now},
    )

    # 2. Claim a batch atomically.
    jobs = await db.fetch(CLAIM_SQL, {"now": now, "limit": d.batch_size, "lease": now + timedelta(seconds=d.lease_s)})
    result.claimed = len(jobs)
    if not jobs:
        return result

    contexts = {r["occurrence_id"]: r for r in
                await db.fetch(CONTEXT_SQL, ([j["occurrence_id"] for j in jobs],))}

    # 3. Process with bounded concurrency (provider calls are I/O bound).
    sem = asyncio.Semaphore(d.concurrency)

    async def run(job: dict) -> None:
        async with sem:
            try:
                outcome = await _process(db, notifier, job, contexts.get(job["occurrence_id"]), now, cfg)
            except Exception:
                log.exception("job %s crashed; lease expiry will retry it", job["id"])
                outcome = "retried"
            setattr(result, outcome, getattr(result, outcome) + 1)

    await asyncio.gather(*(run(j) for j in jobs))
    return result


async def _process(db: Db, notifier: Notifier, job: dict, ctx: dict | None, now: datetime, cfg: Config) -> str:
    async def finish(status: str, *, error=None, message=None, delivered=None, fire_at=None) -> None:
        await db.execute(FINISH_SQL, {"id": job["id"], "attempts": job["attempts"], "status": status, "now": now,
                                      "error": error, "message": message, "delivered": delivered, "fire_at": fire_at})

    if (now - job["fire_at"]).total_seconds() > cfg.dispatcher.max_lateness_s:
        await finish("cancelled", error="expired: too late to be useful")
        return "skipped"

    if not ctx or ctx["occ_status"] != "upcoming" or ctx["ob_status"] != "active" or ctx["deleted_at"]:
        await finish("cancelled", error="stale: occurrence no longer upcoming")
        return "skipped"

    message = render_message(job_kind=job["kind"], ob_kind=ctx["ob_kind"], category=ctx["category"],
                             payee_name=ctx["payee_name"], amount_minor=ctx["amount_minor"],
                             currency=ctx["currency"].strip(), due_date=ctx["due_date"])
    to = Recipient(user_id=str(ctx["user_id"]), name=ctx["name"], phone=ctx["phone"], email=ctx["email"])

    delivered = list(job["delivered_channels"])
    errors: list[str] = []
    transient = False
    for channel in ctx["channels"]:
        if channel in delivered:  # succeeded on an earlier attempt
            continue
        try:
            await notifier.send(channel, to, message, f"{job['id']}:{channel}")
            delivered.append(channel)
        except PermanentDeliveryError as e:
            errors.append(f"{channel}: {e}")
        except Exception as e:  # unknown errors are treated as transient
            errors.append(f"{channel}: {e}")
            transient = True

    error = "; ".join(errors) or None
    if transient and job["attempts"] < cfg.dispatcher.max_attempts:
        await finish("scheduled", error=error, message=message, delivered=delivered, fire_at=now + backoff(job["attempts"]))
        return "retried"
    if not delivered:
        # Retries exhausted or only permanent errors: park it. 'failed' rows are the
        # DLQ; alert on their rate.
        await finish("failed", error=error, message=message, delivered=delivered)
        return "failed"
    await finish("sent", error=error, message=message, delivered=delivered)
    return "sent"
