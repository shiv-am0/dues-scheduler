"""Scheduler worker: planner sweep (every 15 min) + dispatcher poll (every 2 s).

Run N replicas. FOR UPDATE SKIP LOCKED splits the work between them, so there
is no leader election and no single point of failure. SIGTERM stops claiming
new work and lets in-flight batches finish (graceful deploys).

Run: python -m app.worker"""

from __future__ import annotations

import asyncio
import logging
import signal
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Awaitable, Callable

from app.config import Config
from app.db import Db, migrate
from app.scheduler.dispatcher import run_dispatcher_tick
from app.scheduler.notifier import ConsoleNotifier, Notifier
from app.scheduler.planner import run_planner_sweep

log = logging.getLogger("worker")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _loop(name: str, every_s: float, stop: asyncio.Event, fn: Callable[[], Awaitable[None]]) -> None:
    while not stop.is_set():
        try:
            await fn()
        except Exception:
            log.exception("[%s] tick failed; retrying next tick", name)  # never let one bad tick kill the loop
        try:
            await asyncio.wait_for(stop.wait(), timeout=every_s)  # interruptible sleep
        except TimeoutError:
            pass


async def run_worker(db: Db, cfg: Config, notifier: Notifier, stop: asyncio.Event,
                     clock: Callable[[], datetime] = utcnow) -> None:
    async def plan() -> None:
        if n := await run_planner_sweep(db, clock(), cfg):
            log.info("[planner] materialised %d occurrences", n)

    async def dispatch() -> None:
        # Drain: keep claiming while full batches come back (catch up after a backlog).
        while not stop.is_set():
            r = await run_dispatcher_tick(db, notifier, clock(), cfg)
            if r.claimed:
                log.info("[dispatcher] %s", asdict(r))
            if r.claimed < cfg.dispatcher.batch_size:
                return

    await asyncio.gather(_loop("planner", cfg.planner.interval_s, stop, plan),
                         _loop("dispatcher", cfg.dispatcher.poll_s, stop, dispatch))


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    cfg = Config()
    db = await Db.connect(cfg.database_url, cfg.db_pool_size)
    await migrate(db)
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    log.info("worker started")
    await run_worker(db, cfg, ConsoleNotifier(), stop)
    await db.close()
    log.info("worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
