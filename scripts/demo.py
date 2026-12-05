"""End-to-end demo against the running stack (docker compose up).

Creates a user with the 6 obligations from the brief, then uses the dev-only
/dev/scheduler/tick endpoint to "time travel" through a month and shows which
reminders fire, how mark-paid silences the rest, and the error envelope.

Run: docker compose exec api python scripts/demo.py   (or: uv run python scripts/demo.py)"""

import json
import os
import sys
from datetime import date, datetime, timedelta, timezone

import httpx

API = os.environ.get("API_URL", "http://localhost:8000")
c = httpx.Client(base_url=API, timeout=10)


def show(title: str, r: httpx.Response) -> dict:
    print(f"\n== {title}  [{r.request.method} {r.request.url.path} -> {r.status_code}]")
    body = r.json() if r.content else {}
    print(json.dumps(body, indent=2, ensure_ascii=False)[:1200])
    return body


def tick(at: datetime) -> None:
    r = c.post("/dev/scheduler/tick", json={"now": at.isoformat()})
    if r.status_code == 404:
        sys.exit("dev routes are disabled; set ENABLE_DEV_ROUTES=true")
    d = r.json()["dispatched"]
    print(f"   tick @ {at:%Y-%m-%d %H:%M} UTC -> sent={d['sent']} skipped={d['skipped']} retried={d['retried']}")


signup = show("Sign up", c.post("/v1/users", json={"name": "Asha", "timezone": "Asia/Kolkata", "reminder_time": "09:00"}))
c.headers["authorization"] = f"Bearer {signup['token']}"

items = [
    {"kind": "salary", "category": "cook", "payee_name": "Ramesh", "amount_minor": 800000, "due_day": 1},
    {"kind": "salary", "category": "cleaner", "payee_name": "Sunita", "amount_minor": 500000, "due_day": 1},
    {"kind": "salary", "category": "driver", "payee_name": "Raju", "amount_minor": 1800000, "due_day": 1},
    {"kind": "salary", "category": "dog_walker", "payee_name": "Vikram", "amount_minor": 300000, "due_day": 5},
    {"kind": "bill", "category": "rent", "payee_name": "Mr. Sharma", "amount_minor": 3500000, "due_day": 5},
    {"kind": "bill", "category": "electricity", "payee_name": "BESCOM", "due_day": 15},  # variable amount
]
for i, item in enumerate(items):
    r = c.post("/v1/obligations", json=item, headers={"idempotency-key": f"demo-{signup['user']['id']}-{i}"})
    print(f"   created {item['category']:<11} next_due={r.json().get('next_due_date')} ({r.status_code})")

occ = show("This month's dues", c.get("/v1/occurrences"))["data"]
cook = next(o for o in occ if o["obligation"]["payee_name"] == "Ramesh")
pay_cook_on = date.fromisoformat(cook["due_date"]) - timedelta(days=1)

# Time-travel: run the scheduler at 09:15 IST (inside the 15-min jitter window) each day for ~6 weeks.
print(f"\n== Time travel: scheduler runs at 09:15 IST each day; cook gets paid on {pay_cook_on} "
      "(so the cook's due-day and overdue reminders must NOT fire)")
today = date.today()
for d in range(0, 42):
    day = today + timedelta(days=d)
    tick(datetime(day.year, day.month, day.day, 3, 45, tzinfo=timezone.utc))
    if day == pay_cook_on:
        r = c.post(f"/v1/occurrences/{cook['id']}/mark-paid", json={})
        print(f"   mark-paid cook -> {r.status_code} {r.json()['status']}")

notes = c.get("/v1/notifications").json()["data"]
print(f"\n== {len(notes)} reminders delivered (newest first):")
for n in notes[:12]:
    print(f"   {n['sent_at'][:16]}  {n['message']}")

show("Validation error example", c.post("/v1/obligations", json={"kind": "salary", "category": "rent",
                                                                  "payee_name": "", "due_day": 40}))
show("Business-rule error example", c.post("/v1/obligations", json={"kind": "salary", "category": "rent",
                                                                     "payee_name": "X", "due_day": 1, "amount_minor": 1}))
