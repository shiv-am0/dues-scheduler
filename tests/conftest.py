"""Test harness: real Postgres (compose `reminders_test` DB), tables truncated
between tests, a controllable clock, and a FakeNotifier that records sends."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime

import httpx
import pytest

from app.config import Config
from app.db import Db, migrate
from app.main import create_app
from app.scheduler.dispatcher import run_dispatcher_tick
from app.scheduler.notifier import FakeNotifier

TEST_DB = os.environ.get("TEST_DATABASE_URL",
                         "postgresql://reminders:reminders@localhost:55432/reminders_test")

COOK = {"kind": "salary", "category": "cook", "payee_name": "Ramesh", "amount_minor": 800000, "due_day": 1}


def utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


@pytest.fixture(scope="session")
async def db():
    d = await Db.connect(TEST_DB, size=5)
    await migrate(d)
    yield d
    await d.close()


@dataclass
class Session:
    client: httpx.AsyncClient
    token: str
    user: dict

    async def req(self, method: str, url: str, json=None, headers: dict | None = None) -> httpx.Response:
        return await self.client.request(method, url, json=json,
                                         headers={"authorization": f"Bearer {self.token}", **(headers or {})})


@dataclass
class Harness:
    db: Db
    cfg: Config
    client: httpx.AsyncClient
    notifier: FakeNotifier
    now: list = field(default_factory=list)

    def set_now(self, iso: str) -> None:
        self.now[0] = utc(iso)

    async def signup(self, **extra) -> Session:
        r = await self.client.post("/v1/users", json={"name": "Asha", **extra})
        assert r.status_code == 201, r.text
        return Session(self.client, r.json()["token"], r.json()["user"])

    async def tick(self, iso: str):
        self.set_now(iso)
        return await run_dispatcher_tick(self.db, self.notifier, utc(iso), self.cfg)


@pytest.fixture
async def t(db):
    await db.execute("TRUNCATE users, obligations, occurrences, notification_jobs, idempotency_keys")
    cfg = Config(jitter_window_minutes=0, enable_dev_routes=True)
    now = [utc("2026-12-05T06:00:00Z")]  # Dec 5, 11:30 IST
    notifier = FakeNotifier()
    app = create_app(db=db, cfg=cfg, clock=lambda: now[0], notifier=notifier)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield Harness(db, cfg, client, notifier, now)
