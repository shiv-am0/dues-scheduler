"""FastAPI app factory. HTTP layer only: routing, auth, validation, error
envelope. Handlers parse input -> call a service -> return JSON. The API is
stateless, so it scales horizontally behind a load balancer.

Run: uvicorn app.main:app"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Callable

from fastapi import FastAPI, Request

from app.api import errors
from app.api.routes import dev, obligations, occurrences, users
from app.config import Config
from app.db import Db, migrate
from app.scheduler.notifier import ConsoleNotifier, Notifier
from app.services.common import Deps


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def create_app(*, db: Db | None = None, cfg: Config | None = None, clock: Callable[[], datetime] = utcnow,
               notifier: Notifier | None = None) -> FastAPI:
    cfg = cfg or Config()
    notifier = notifier or ConsoleNotifier()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned = db is None
        conn = db or await Db.connect(cfg.database_url, cfg.db_pool_size)
        if owned:
            await migrate(conn)  # no-op when the compose `migrate` job already ran
        app.state.deps = Deps(db=conn, cfg=cfg, clock=clock)
        app.state.notifier = notifier
        yield
        if owned:
            await conn.close()

    app = FastAPI(title="Salary & Bill Reminders", version="0.1.0", lifespan=lifespan)
    if db is not None:  # tests inject a db and skip lifespan
        app.state.deps = Deps(db=db, cfg=cfg, clock=clock)
        app.state.notifier = notifier
    errors.install(app)

    @app.get("/healthz", tags=["ops"])
    async def healthz(request: Request):
        await request.app.state.deps.db.execute("SELECT 1")
        return {"ok": True}

    for r in (users.router, obligations.router, occurrences.router):
        app.include_router(r)
    if cfg.enable_dev_routes:
        app.include_router(dev.router)
    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
app = create_app()
