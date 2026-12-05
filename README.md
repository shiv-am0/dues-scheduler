# Salary & Bill Reminders

Reminds users to pay monthly staff salaries (cook, cleaner, driver, dog-walker) and bills (rent, electricity). Designed for 1M users.

**Stack:** Python 3.13 · FastAPI · Pydantic v2 · PostgreSQL 17 (psycopg 3, raw SQL) · Docker Compose

**Read [DESIGN.md](DESIGN.md) first.** It covers the architecture, data model, APIs, scheduling, validation and error handling, service choices and scale math.

## Run it

```bash
docker compose up -d --build                     # postgres, migrate (one-shot), api :8000, worker ×2
curl localhost:8000/healthz                       # {"ok":true}
docker compose exec api pytest -q                 # 31 tests against real Postgres
docker compose exec api python scripts/demo.py    # end-to-end walkthrough with time travel
```

Interactive API docs (OpenAPI): http://localhost:8000/docs

Local dev without Docker for the app (Postgres still from compose):

```bash
docker compose up -d postgres
uv sync
uv run pytest -q
ENABLE_DEV_ROUTES=true uv run uvicorn app.main:app --reload
uv run python -m app.worker
```

## Try it with curl

```bash
TOKEN=$(curl -s localhost:8000/v1/users -H 'content-type: application/json' \
  -d '{"name":"Asha","timezone":"Asia/Kolkata","reminder_time":"09:00"}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["token"])')
H="authorization: Bearer $TOKEN"

# Create: amounts are integer paise (₹8,000 = 800000). Safe to retry thanks to Idempotency-Key.
curl -s localhost:8000/v1/obligations -H "$H" -H 'content-type: application/json' -H 'idempotency-key: cook-1' \
  -d '{"kind":"salary","category":"cook","payee_name":"Ramesh","amount_minor":800000,"due_day":1}'

curl -s localhost:8000/v1/occurrences -H "$H"                     # what's due this month (+ overdue)
curl -s -X POST localhost:8000/v1/occurrences/<id>/mark-paid -H "$H"
curl -s -X POST localhost:8000/dev/scheduler/tick -H 'content-type: application/json' \
  -d '{"now":"2026-12-29T03:45:00Z"}'                                 # dev: run the scheduler "in the future"
curl -s localhost:8000/v1/notifications -H "$H"                    # what was sent
```

## Layout

```
app/
  main.py               FastAPI app factory, router wiring
  config.py             settings (env-driven)
  db.py                 psycopg pool, transactions, migration runner (python -m app.db)
  migrations/           SQL schema: tables, partial/unique indexes, CHECK constraints
  api/                  schemas (validation), auth, error envelope, routes/
  services/             business logic: users, obligations (CRUD), occurrences (pay/skip/snooze), idempotency
  scheduler/            planner (materialise), dispatcher (claim → send → retry), notifier interface
  domain/               pure logic: recurrence/timezone math, messages, ids (UUIDv7), errors
  worker.py             planner + dispatcher loops (python -m app.worker)
tests/                  recurrence unit tests, API tests, scheduler/concurrency tests
scripts/demo.py         end-to-end demo against the running stack
```
