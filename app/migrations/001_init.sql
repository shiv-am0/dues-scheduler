-- ============================================================================
-- Dues Scheduler schema: salary & bill reminders.
--
-- Three layers of data:
--   1. obligations        -> what the user told us ("pay cook Rs 8000 on the 1st")   [source of truth]
--   2. occurrences        -> one row per obligation per month ("Dec 2026 cook salary") [derived]
--   3. notification_jobs  -> one row per reminder to fire ("3 days before", "due day") [derived]
--
-- Layers 2 and 3 are *projections* of layer 1. They can always be rebuilt,
-- which is what makes edits/pauses/deletes safe: cancel the future, re-plan.
-- Every table carries user_id so we can shard by user_id later (e.g. Citus).
-- ============================================================================

CREATE TABLE IF NOT EXISTS users (
  id              uuid PRIMARY KEY,                 -- UUIDv7 (time-ordered, index friendly)
  name            text        NOT NULL,
  phone           text        UNIQUE,               -- E.164, used for SMS / WhatsApp
  email           text,
  timezone        text        NOT NULL DEFAULT 'Asia/Kolkata',   -- IANA name
  reminder_time   text        NOT NULL DEFAULT '09:00',          -- local HH:MM
  channels        text[]      NOT NULL DEFAULT '{push}',
  created_at      timestamptz NOT NULL DEFAULT now(),
  updated_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS obligations (
  id                  uuid PRIMARY KEY,
  user_id             uuid        NOT NULL REFERENCES users(id),
  kind                text        NOT NULL CHECK (kind IN ('salary', 'bill')),
  category            text        NOT NULL,         -- cook | cleaner | driver | dog_walker | rent | electricity | other
  payee_name          text        NOT NULL,
  amount_minor        bigint      CHECK (amount_minor IS NULL OR amount_minor > 0),  -- paise; NULL = variable (e.g. electricity)
  currency            char(3)     NOT NULL DEFAULT 'INR',
  due_day             smallint    NOT NULL CHECK (due_day BETWEEN 1 AND 31),           -- 31 => last day of month
  remind_days_before  smallint[]  NOT NULL DEFAULT '{3,0}',
  start_date          date        NOT NULL,
  end_date            date,
  status              text        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused')),
  notes               text,
  version             integer     NOT NULL DEFAULT 1,  -- optimistic concurrency (If-Match)
  next_due_date       date,                            -- planner cursor: first cycle NOT yet materialised
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  deleted_at          timestamptz,                     -- soft delete, keeps payment history intact
  CHECK (end_date IS NULL OR end_date >= start_date)
);
-- List a user's obligations (cursor pagination on id).
CREATE INDEX IF NOT EXISTS obligations_user_idx
  ON obligations (user_id, id) WHERE deleted_at IS NULL;
-- Planner sweep: "which active obligations need their next month materialised?"
CREATE INDEX IF NOT EXISTS obligations_planner_idx
  ON obligations (next_due_date) WHERE deleted_at IS NULL AND status = 'active';

CREATE TABLE IF NOT EXISTS occurrences (
  id                  uuid PRIMARY KEY,
  obligation_id       uuid        NOT NULL REFERENCES obligations(id),
  user_id             uuid        NOT NULL,
  due_date            date        NOT NULL,
  amount_minor        bigint,                          -- snapshot at planning time
  status              text        NOT NULL DEFAULT 'upcoming'
                        CHECK (status IN ('upcoming', 'paid', 'skipped', 'cancelled')),
  paid_at             timestamptz,
  paid_amount_minor   bigint,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);
-- At most one live occurrence per obligation per due date. This is the
-- idempotency guard that lets the planner run twice (or concurrently) safely.
CREATE UNIQUE INDEX IF NOT EXISTS occurrences_live_uq
  ON occurrences (obligation_id, due_date) WHERE status <> 'cancelled';
CREATE INDEX IF NOT EXISTS occurrences_user_due_idx
  ON occurrences (user_id, due_date);

CREATE TABLE IF NOT EXISTS notification_jobs (
  id                  uuid PRIMARY KEY,
  occurrence_id       uuid        NOT NULL REFERENCES occurrences(id),
  user_id             uuid        NOT NULL,
  kind                text        NOT NULL,            -- before_3d | due_day | overdue | snooze
  fire_at             timestamptz NOT NULL,            -- UTC instant
  status              text        NOT NULL DEFAULT 'scheduled'
                        CHECK (status IN ('scheduled', 'processing', 'sent', 'cancelled', 'failed')),
  attempts            integer     NOT NULL DEFAULT 0,
  locked_until        timestamptz,                     -- lease; expired lease => job is re-claimed
  delivered_channels  text[]      NOT NULL DEFAULT '{}',  -- so a retry never re-sends a channel that succeeded
  message             text,
  last_error          text,
  sent_at             timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now(),
  UNIQUE (occurrence_id, kind)                         -- one "3 days before" per occurrence, ever
);
-- The dispatcher's hot path: "scheduled jobs whose time has come, oldest first".
-- Partial index => only pending rows are indexed, so it stays small even with
-- hundreds of millions of historical rows. (In prod: also partition by month on fire_at.)
CREATE INDEX IF NOT EXISTS notification_jobs_due_idx
  ON notification_jobs (fire_at) WHERE status = 'scheduled';
CREATE INDEX IF NOT EXISTS notification_jobs_lease_idx
  ON notification_jobs (locked_until) WHERE status = 'processing';
CREATE INDEX IF NOT EXISTS notification_jobs_user_idx
  ON notification_jobs (user_id, sent_at) WHERE status = 'sent';
CREATE INDEX IF NOT EXISTS notification_jobs_occurrence_idx
  ON notification_jobs (occurrence_id);

-- Idempotency-Key support for POST requests: a retried request (flaky mobile
-- network) replays the stored response instead of creating a duplicate.
CREATE TABLE IF NOT EXISTS idempotency_keys (
  user_id          uuid        NOT NULL,
  key              text        NOT NULL,
  request_hash     text        NOT NULL,
  response_status  integer     NOT NULL,
  response_body    jsonb       NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),   -- purge after 24h
  PRIMARY KEY (user_id, key)
);
