# Dues Scheduler

Reminds users to pay monthly staff salaries (cook, cleaner, driver, dog-walker) and bills (rent, electricity). Designed for 1M users.

**Stack:** Python 3.13 · FastAPI · Pydantic v2 · PostgreSQL 17 (psycopg 3, raw SQL) · Docker Compose · plain HTML/CSS/JS frontend

**Read [DESIGN.md](DESIGN.md) first.** It covers the architecture, data model, APIs, scheduling, validation and error handling, service choices and scale math.

## Run it

```bash
docker compose up -d --build                     # postgres, migrate (one-shot), api :8000, worker ×2
```

Then open **http://localhost:8000**:

| URL | What |
|---|---|
| http://localhost:8000 | Web app |
| http://localhost:8000/docs | Interactive API docs (OpenAPI) |
| http://localhost:8000/healthz | Health check |

```bash
docker compose exec api pytest -q                 # 33 tests against real Postgres
docker compose exec api python scripts/demo.py    # scripted end-to-end walkthrough
docker compose down                               # stop (add -v to also wipe the database)
```

## The web app

A single page with no framework and no build step, served by the API itself (`app/web/`).

- **Sign up:** name, timezone (detected from your browser) and the time you want reminders.
- **Dues:** this month's payments with status (due today, in N days, overdue, paid, skipped) and the actions **Mark paid**, **Skip** and **Snooze 1 day**. Paying cancels the remaining reminders for that bill.
- **Recurring payments:** add, edit, pause/resume and delete your cook, cleaner, driver, dog-walker, rent and electricity. **"Add a sample household"** fills in all six in one click.
- **Reminders:** what's scheduled next, and what has been sent.
- **Settings:** change timezone or reminder time, and every pending reminder is rescheduled.
- **Time travel (dev only):** runs the scheduler as if it were later, so you can watch a month of reminders fire in seconds. **Jump to next reminder** fires the next one; **+1 day** steps forward. Skipping more than 12 hours past a reminder drops it, the same as after a real outage.

A few behaviours you can try from the UI:
- **Server-side validation shown inline.** Forms send whatever you type, and the API's errors appear next to the right field. For example, save a salary without an amount.
- **No duplicates.** Each "Add" dialog sends an `Idempotency-Key`, so a double-click can't create two copies.
- **Concurrent edits.** Edits send `If-Match: <version>`. If the item changed on another device, the form reloads the latest version instead of overwriting it.

### Demo in 60 seconds
1. Open http://localhost:8000, enter a name, and click **Get started**.
2. Click **Add a sample household**.
3. Click **Mark paid** on one of the 1st-of-month salaries.
4. In **Time travel**, click **Jump to next reminder** a few times and watch the **Reminders → Sent** tab fill up. The bill you paid gets no more reminders.

## Local development (without Docker for the app)

```bash
docker compose up -d postgres
uv sync
uv run pytest -q
ENABLE_DEV_ROUTES=true uv run uvicorn app.main:app --reload    # http://localhost:8000
uv run python -m app.worker                                     # scheduler loops
```

## Try the API with curl

```bash
TOKEN=$(curl -s localhost:8000/v1/users -H 'content-type: application/json' \
  -d '{"name":"Asha","timezone":"Asia/Kolkata","reminder_time":"09:00"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')
H="authorization: Bearer $TOKEN"

# Create: amounts are integer paise (₹8,000 = 800000). Safe to retry thanks to Idempotency-Key.
curl -s localhost:8000/v1/obligations -H "$H" -H 'content-type: application/json' -H 'idempotency-key: cook-1' \
  -d '{"kind":"salary","category":"cook","payee_name":"Ramesh","amount_minor":800000,"due_day":1}'

curl -s localhost:8000/v1/occurrences -H "$H"                          # what's due this month (+ overdue)
curl -s -X POST localhost:8000/v1/occurrences/<id>/mark-paid -H "$H"
curl -s "localhost:8000/v1/notifications?status=scheduled" -H "$H"     # upcoming reminders
curl -s -X POST localhost:8000/dev/scheduler/tick -H 'content-type: application/json' \
  -d '{"now":"2026-12-29T03:45:00Z"}'                                      # dev: run the scheduler "in the future"
curl -s localhost:8000/v1/notifications -H "$H"                         # what was sent
```

## Layout

```
app/
  main.py               FastAPI app factory, router wiring, serves the web UI
  config.py             settings (env-driven)
  db.py                 psycopg pool, transactions, migration runner (python -m app.db)
  migrations/           SQL schema: tables, partial/unique indexes, CHECK constraints
  api/                  schemas (validation), auth, error envelope, routes/
  services/             business logic: users, obligations (CRUD), occurrences (pay/skip/snooze), idempotency
  scheduler/            planner (materialise), dispatcher (claim → send → retry), notifier interface
  domain/               pure logic: recurrence/timezone math, messages, ids (UUIDv7), errors
  web/                  frontend: index.html, styles.css, app.js (vanilla JS, light/dark, mobile-friendly)
  worker.py             planner + dispatcher loops (python -m app.worker)
tests/                  recurrence unit tests, API tests, scheduler/concurrency tests
scripts/demo.py         scripted end-to-end demo against the running stack
```
