"""Dev-only: run planner + dispatcher as if it were `now`. Lets the demo show
a month of reminders in seconds. Never mounted when ENABLE_DEV_ROUTES is off."""

from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Body, Request

from app.api.schemas import DevTick
from app.scheduler.dispatcher import run_dispatcher_tick
from app.scheduler.planner import run_planner_sweep

router = APIRouter(prefix="/dev", tags=["dev"])


@router.get("/status")
async def status(request: Request):
    """Lets the UI know time-travel controls are available."""
    return {"enabled": True, "server_now": request.app.state.deps.clock().isoformat()}


@router.post("/scheduler/tick")
async def tick(request: Request, body: Annotated[DevTick, Body()] = DevTick()):
    deps = request.app.state.deps
    at = body.now or deps.clock()
    planned = await run_planner_sweep(deps.db, at, deps.cfg)
    dispatched = await run_dispatcher_tick(deps.db, request.app.state.notifier, at, deps.cfg)
    return {"now": at.isoformat(), "planned": planned, "dispatched": asdict(dispatched)}
