# Dues Scheduler: design for 1M users

A product that reminds users to pay their household staff (cook, cleaner, driver, dog-walker) and monthly bills (rent, electricity). This doc covers the data model, APIs, scheduling, validation and error handling, the services I'd use and why, and how it scales. The repo contains a working implementation of all of it (FastAPI + Postgres + Docker Compose, a small web UI, 33 tests).

---

## 1. Assumptions & back-of-envelope numbers

| Quantity | Estimate | Notes |
|---|---|---|
| Users | 1M | Mostly India, so mostly one timezone (IST). |
| Obligations per user | ~6 | 4 staff + rent + electricity. |
| **Obligations** | **~6M rows** | ~300 B each, about 2 GB with indexes. Small. |
| Occurrences (one per obligation per month) | ~6M/month, ~72M/year | Partition by month; archive old ones. |
| Reminder jobs (3-day, due day, overdue) | ~18M/month created, ~12M sent | Overdue reminders are only sent if the item is still unpaid. |
| API traffic | ~200k DAU × ~10 req ≈ 25 RPS average, ~250 RPS peak | Easy. Two API pods. |
| **Notification peak** | **~3M reminders at 09:00 IST on the 1st** | Salaries and rent cluster on the 1st. **This is the real scaling problem.** |

The interesting load isn't CRUD. It's the **thundering herd at 9 AM on the 1st**. Spreading it with a deterministic per-user jitter of 0–14 minutes gives 3M / 900 s ≈ **3.3k sends/s**. That's well within Postgres, and well within FCM's default quota (about 600k messages per minute).

---

## 2. Architecture

```mermaid
flowchart LR
  App[Mobile app] -->|HTTPS + JWT| LB[Load balancer]
  LB --> API1[API pod]
  LB --> API2[API pod]
  API1 & API2 -->|CRUD + plan in same txn| PG[(Postgres\nobligations / occurrences / notification_jobs)]
  subgraph Workers [Worker pods, N replicas, no leader]
    P[Planner\nevery 15 min] 
    D[Dispatcher\nevery 2 s]
  end
  P -->|SKIP LOCKED: materialise next cycles| PG
  D -->|SKIP LOCKED: claim due jobs| PG
  D -->|prod: per-channel queues| Q[[SQS push / whatsapp / sms / email + DLQ]]
  Q --> S[Sender workers] --> FCM[FCM/APNs] & WA[WhatsApp BSP] & SMS[SMS DLT] & SES[SES email]
```

There are two deployables:
- **API.** Stateless; scales horizontally behind a load balancer.
- **Worker.** Runs the planner and the dispatcher. Scales horizontally with no leader election: `FOR UPDATE SKIP LOCKED` hands disjoint rows to each replica. The compose file runs 2 worker replicas to show this.

In this repo the dispatcher calls the `Notifier` interface directly. In production that call becomes "publish to the per-channel SQS queue". That keeps a slow SMS provider from holding a DB-claimed batch.

---

## 3. Data model: rules vs. derived rows

```
users ──< obligations ──< occurrences ──< notification_jobs
          (the rule)      (one per month)  (one per reminder)
          SOURCE OF TRUTH   DERIVED           DERIVED
```

| Table | What it holds | Key design points |
|---|---|---|
| `users` | `timezone` (IANA), `reminder_time` (local HH:MM), `channels[]` | `reminder_time` is local time, so "9 AM" stays 9 AM across DST. |
| `obligations` | kind (salary/bill), category, payee, `amount_minor` (paise), `due_day` 1–31, `remind_days_before[]`, start/end dates, status, `version`, `next_due_date` | Money is stored as integer paise, never floats. `amount_minor` NULL means a variable bill (electricity). `next_due_date` is the **planner's cursor**. `version` supports optimistic locking. `deleted_at` is a soft delete. |
| `occurrences` | `due_date`, amount snapshot, status upcoming/paid/skipped/cancelled | Partial unique index `(obligation_id, due_date) WHERE status <> 'cancelled'` makes planning idempotent. **"Overdue" is computed, never stored**; storing it would need a daily job flipping millions of rows. |
| `notification_jobs` | `kind`, `fire_at` (UTC), status, attempts, `locked_until`, `delivered_channels[]` | `UNIQUE(occurrence_id, kind)` means a reminder can never be duplicated. A partial index on `fire_at WHERE status='scheduled'` keeps the dispatcher's hot index tiny, even with hundreds of millions of historical rows. |
| `idempotency_keys` | `(user_id, key)`, request hash, stored response | Used to replay retried POSTs. |

**Why split rules from derived rows?** Because the derived rows can always be rebuilt from the obligation, every hard case uses the same simple move: *cancel the unpaid future, then re-plan*. That covers edit, pause, resume, delete and timezone change. History (paid and skipped) is never touched.

All tables carry `user_id`, so sharding by `user_id` later (e.g. Citus) needs no schema change. IDs are **UUIDv7** (time-ordered). Inserts stay append-only in the B-tree, and the ID doubles as a cursor for pagination.

---

## 4. APIs

| Method & path | Purpose | Logic worth noting |
|---|---|---|
| `POST /v1/users` | Sign up; returns a bearer token | Stand-in for Firebase/Cognito phone-OTP auth. 409 `PHONE_TAKEN` if the phone is already registered. |
| `GET /v1/users/me`, `PATCH /v1/users/me` | Profile and preferences | Changing `timezone` or `reminder_time` **re-plans** every active obligation (at most 50) in the same transaction. |
| `POST /v1/obligations` | Create a salary or bill | Optional `Idempotency-Key` header. Plans the first cycle in the same transaction, so the response already has `next_due_date`. Limit of 50 per user. |
| `GET /v1/obligations?kind&status&limit&cursor` | List | **Keyset pagination** on UUIDv7: O(limit) at any depth and stable under inserts (unlike OFFSET). |
| `GET /v1/obligations/{id}` | Read one | Another user's ID returns **404, not 403**, so the API doesn't reveal that it exists. |
| `PATCH /v1/obligations/{id}` | Partial update | `If-Match: <version>` gives a 409 on concurrent edits. Validation runs on the merged state. Re-plans only if a schedule field changed. Pausing cancels everything unpaid. |
| `DELETE /v1/obligations/{id}` | Soft delete | Cancels all pending reminders; paid history stays. |
| `GET /v1/occurrences?from&to&status` | The home screen: what's due | Defaults to this month plus overdue items carried over from earlier months. Range capped at 366 days. |
| `POST /v1/occurrences/{id}/mark-paid` | Mark paid | Cancels the remaining reminders atomically. **Idempotent**: a double tap returns 200. Paying a skipped occurrence is a 409. Rejects `paid_at` in the future (5-minute allowance for clock skew). |
| `POST /v1/occurrences/{id}/skip` | "Cook is on leave this month" | Cancels that month's reminders. Idempotent. |
| `POST /v1/occurrences/{id}/snooze` | Remind again in N hours (1–72) | Upserts a single `snooze` job, so re-snoozing moves it rather than adding another. |
| `GET /v1/notifications?status=sent\|scheduled` | Reminder history (inbox), or what is coming next | The UI shows "next reminder" from the scheduled list. |
| `POST /dev/scheduler/tick` | Dev only: run the scheduler as of any `now` | Powers the demo. Not mounted in production. |

**Why the API is shaped this way**
- **Obligation** is the CRUD resource.
- **Occurrence** is what the user *acts on*.
- The state changes (paid, skipped, snoozed) are explicit **action endpoints**, not a generic `PATCH status`. That lets each action enforce its own transition rules and stay idempotent.

---

## 5. Scheduling: the core

**Principles**
- No cron entry per reminder.
- No in-memory timers.
- No generating reminders "forever".
- **Postgres is the delay queue**, and every step is idempotent.

### 5.1 Planner (rolling horizon)
- Each obligation's cursor, `next_due_date`, points at the first month not yet materialized.
- The planner materializes every cycle due within **35 days**:
  - one `occurrence` row;
  - `notification_jobs` for each offset (3 days before, due day) plus an `overdue` job the day after;
  - then it advances the cursor.
- **When it runs:**
  - **Inside the API transaction** on create, edit or resume, so the user sees the schedule immediately.
  - **As a sweep every 15 minutes**, which claims batches with `FOR UPDATE SKIP LOCKED` (`ORDER BY next_due_date LIMIT 500`). Any number of workers can run it with no coordination.
- **Bounded size:** pending rows stay at roughly 1–2 months per obligation, regardless of how long users stay.
- **Date math:**
  - `due_day = 31` clamps to the end of the month. The next date is computed from (year, month) and the **original** `due_day`, so it goes Jan 31, Feb 28, Mar 31 and doesn't drift to the 28th forever.
  - `fire_at` = the user's local date + `reminder_time`, converted to UTC per occurrence with `zoneinfo`. That makes it DST-correct; there are no fixed offsets.
  - Jitter is `crc32(user_id) % 15` minutes. Each user's reminder lands at the same minute every month (predictable), while the population is spread out.
  - Reminders whose time has already passed when they're planned are dropped. For example, creating an obligation on the 30th for the 1st doesn't fire an instant "due in 3 days".

### 5.2 Dispatcher (every 2 seconds per worker)

```sql
UPDATE notification_jobs j SET status='processing', attempts=attempts+1, locked_until=now()+'5 min'
FROM (SELECT id FROM notification_jobs
      WHERE status='scheduled' AND fire_at <= now()
      ORDER BY fire_at LIMIT 500 FOR UPDATE SKIP LOCKED) due
WHERE j.id = due.id RETURNING ...
```

| Concern | Mechanism |
|---|---|
| Many workers, no double claim | `SKIP LOCKED`. Tested: 4 concurrent dispatchers send 20 reminders exactly once. |
| Worker crashes mid-send | **Lease.** `locked_until` expires and the job returns to `scheduled`. |
| User paid or deleted after the job was planned | **Send-time guard.** The occurrence and obligation state is re-checked just before sending; a stale job is cancelled. |
| Provider outage (5xx, timeout) | **Retry** with exponential backoff (30 s up to a 1 h cap, ±20% jitter) by moving `fire_at` forward. Retries reuse the normal scheduling path; there's no separate retry queue. |
| Permanent error (bad token) | No retry; the job goes to `failed`. Failed jobs act as the dead-letter queue; alert on their rate. |
| Push succeeded but SMS failed | `delivered_channels[]` records what succeeded, so a retry only resends SMS. |
| A slow worker whose lease expired finishes late | **Fencing.** The final UPDATE requires `status='processing' AND attempts=<claimed>`, so it can't overwrite the newer attempt. |
| Dispatcher was down for a day | **Lateness cutoff.** Jobs more than 12 hours late are dropped. Sending "due in 3 days" after the due date is noise. |
| N+1 queries | Context (occurrence, obligation, user) is loaded for the **whole batch in one query**. |
| Backlog catch-up | The loop keeps claiming while full batches come back. |

Delivery is **at-least-once**. Each send carries an idempotency key, `job_id:channel`, so providers or senders can dedupe.

### 5.3 Why a DB-backed queue instead of …

| Option | Verdict |
|---|---|
| Cron per user / per reminder | 18M cron entries a month, impossible to edit or cancel. No. |
| In-process timers (APScheduler, setTimeout) | Lost on restart; doesn't scale horizontally. No. |
| SQS delay queues | Maximum delay is 15 minutes; reminders are days ahead. No. |
| Redis sorted set (score = fire_at) | Fast, but becomes a second source of truth that must stay in sync with Postgres; cancelling by occurrence is awkward. A possible *cache* later. |
| EventBridge Scheduler / Cloud Tasks | Managed and scales to millions. But every edit or timezone change means N API calls to re-plan, you can't query "what's pending" with SQL, and it adds vendor lock-in. **Viable alternative.** |
| Temporal | Durable timers per workflow are elegant, but it's heavy to operate for what is essentially "rows with a timestamp". |
| **Postgres + SKIP LOCKED (chosen)** | The throughput needed (thousands per second) is well within Postgres. **"Mark paid" and "cancel the reminders" commit in one transaction, so there's no dual-write problem.** It's queryable, and simple to operate. |

---

## 6. Validation & error handling

**Validation happens in two layers**

| Layer | Where | Catches |
|---|---|---|
| **Shape** | Pydantic models (`app/api/schemas.py`) | Types and ranges (`due_day` 1–31, amount > 0 and ≤ ₹1 crore, offsets 0–15 with at most 3, HH:MM, E.164 phone, valid IANA timezone, real calendar dates such as rejecting 2027-02-30). **`extra='forbid'`** rejects unknown fields, so a typo like `dueday` fails loudly. **Strict ints** reject `"8000"` and `8000.5`. Datetimes must include a timezone. |
| **Business rules** | `validate_obligation_rules` / `validate_user_rules` | The category must match the kind (rent is not a salary). Salaries need an amount; bills may omit it. Offsets must be unique. `end_date` must be on or after `start_date`. SMS/WhatsApp need a phone. Checked on the **merged** state for PATCH. |
| **State** | Services | Can't pay a skipped occurrence. Version conflicts. Per-user limit. `paid_at` not in the future. |
| **Database** | CHECK constraints and unique indexes | The last line of defense; also makes concurrency safe. |

**One error envelope everywhere:** `{"error": {"code", "message", "details", "request_id"}}`. Clients switch on the stable `code`. `request_id` is also returned as the `x-request-id` header, for support and log correlation.

| Status | When |
|---|---|
| 400 `VALIDATION_ERROR` / `INVALID_JSON` | Malformed request. FastAPI's default 422 is remapped so that **422 means only "valid shape, broken business rule"**. |
| 401 `UNAUTHENTICATED` | Missing or forged token. |
| 404 `NOT_FOUND` / `ROUTE_NOT_FOUND` | Includes other users' resources, so existence isn't revealed. |
| 409 `VERSION_CONFLICT` / `INVALID_STATE` / `PHONE_TAKEN` | Concurrency and state-machine conflicts. |
| 413 `PAYLOAD_TOO_LARGE` | Body larger than 16 KB. |
| 422 `INVALID_OBLIGATION` / `LIMIT_EXCEEDED` / `IDEMPOTENCY_KEY_REUSED` / … | Business rules. |
| 429 | Rate limit, enforced at the gateway or with a Redis token bucket (not in the code). |
| 500 `INTERNAL` | Logged with the request ID; no internals leaked. |

**Retries and duplicates from clients**
- `Idempotency-Key` on create is stored **in the same transaction** as the insert. A concurrent twin request hits the primary-key violation and replays the winner's response.
- The same key with a different body is a 422.
- Mark-paid and skip are naturally idempotent.

---

## 7. Services I'd use in production, and why

| Need | Service | Why |
|---|---|---|
| API + workers | ECS Fargate or EKS | Stateless containers. Autoscale the API on RPS and workers on **scheduler lag**. |
| Primary DB | RDS/Aurora PostgreSQL (Multi-AZ) + RDS Proxy/PgBouncer | Relational data with transactions across obligation, occurrence and job. `SKIP LOCKED`, partial indexes, partitioning. The proxy pools connections across many pods. |
| Read scaling | 1 read replica | List endpoints can read slightly stale data; writes and scheduling stay on the primary. |
| Fan-out to providers | SQS, one queue per channel + DLQ | Managed, at-least-once, visibility timeout. Isolates channels (an SMS outage doesn't delay push). Kafka is overkill: no replay or ordering needs. |
| Push (primary channel) | FCM (APNs via FCM for iOS) | Free and high throughput. |
| WhatsApp | Meta Cloud API / Gupshup / Twilio | Highest engagement in India. Templates need pre-approval and cost money per message, so it's opt-in. |
| SMS (fallback) | MSG91 / Twilio | India requires TRAI **DLT** registration of sender ID and templates. Paid and rate-limited, so fallback only. |
| Email | Amazon SES | Cheap; good for a monthly summary. |
| Auth | Firebase Auth (phone OTP) | Phone-first users. The API verifies the JWT against cached JWKS. |
| Rate limit / cache | ElastiCache Redis | Shared token buckets across API replicas. Not a source of truth. |
| Observability | OpenTelemetry → Grafana / Datadog | Key SLO is **scheduler lag** = now − oldest `fire_at` still `scheduled`. Also send success per channel, failed (DLQ) rate, and planner backlog. |
| Secrets / CI | Secrets Manager; GitHub Actions → ECR → ECS | Standard. |

---

## 8. Scaling path (when 1M becomes 10M+)
1. **Partition** `notification_jobs` and `occurrences` by month with pg_partman. Drop or archive old partitions so the vacuum and index footprint stays flat.
2. **Hand off after claim.** The dispatcher only claims and publishes to SQS; senders own provider rate limits. DB connections are held only briefly.
3. **Batch finish updates** (one `UPDATE … FROM unnest(...)` per batch). This trades fewer writes for a larger duplicate blast radius if a worker crashes. Today it's one update per job, which is safer.
4. **Shard by `user_id`** (Citus) when one primary is no longer enough. Every query already filters by `user_id`.
5. Widen the jitter window, or let users pick a time, to flatten the 9 AM peak further.

---

## 9. Edge cases handled (all covered by tests)

| Edge case | Handling |
|---|---|
| `due_day = 31` in February | Clamped to the last day of the month, with no drift to the 28th. |
| DST gap (02:30 doesn't exist) | Resolved forward. |
| Timezone or reminder time changed | Pending reminders are re-planned. |
| Obligation created after today's reminder time | Stale reminders are not fired. |
| `due_day` edited mid-cycle | The old future reminders are cancelled and the new ones planned. |
| Pause / resume | Paused cancels pending reminders; resume plans from today. |
| Soft delete | Pending reminders are cancelled; paid history is kept. |
| Paid before the due date | The due-day and overdue reminders are cancelled. |
| Double-tap on "mark paid" | Idempotent; returns 200. |
| Duplicate POST (retry) | Replayed from the `Idempotency-Key`. |
| Concurrent edits | 409 via `If-Match`. |
| Planners or dispatchers running concurrently | No duplicates. |
| Worker crash | The lease expires and another worker re-claims the job. |
| Outage backlog | Jobs more than 12 hours late are dropped. |
| Partial channel failure | Only the failed channel is retried. |
| Variable-amount bills | Amount is optional for bills. |
| Other users' data | Returns 404. |

---

## 10. What I'd build next
- **Payment links:** a UPI deep link in each reminder (`upi://pay?pa=<vpa>&am=8000`) turns "remind" into "pay in one tap". A payment webhook could then mark the occurrence paid automatically.
- **AI features** (consumer-AI angle):
  - natural-language capture ("remind me to pay Ramesh 8k on the 1st") → LLM structured output → `CreateObligation`;
  - reading electricity-bill SMS or emails to fill in the variable amount;
  - learning when each user actually pays and nudging at that time.
- **Staff ledger:** advances, leave deductions and bonuses per month, which naturally become occurrence adjustments.
