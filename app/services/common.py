"""Shared service plumbing: dependencies and DB-row -> JSON serializers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from app.config import Config
from app.db import Db
from app.domain.recurrence import local_date


@dataclass
class Deps:
    db: Db
    cfg: Config
    clock: Callable[[], datetime]  # injected so tests and the demo can time-travel


def _iso(v: datetime | None) -> str | None:
    return v.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if v else None


def _d(v) -> str | None:
    return v.isoformat() if v else None


def user_json(u: dict) -> dict:
    return {
        "id": str(u["id"]), "name": u["name"], "phone": u["phone"], "email": u["email"],
        "timezone": u["timezone"], "reminder_time": u["reminder_time"], "channels": u["channels"],
        "created_at": _iso(u["created_at"]), "updated_at": _iso(u["updated_at"]),
    }


def obligation_json(o: dict) -> dict:
    # Internal columns (deleted_at) never leave the service layer.
    return {
        "id": str(o["id"]), "kind": o["kind"], "category": o["category"], "payee_name": o["payee_name"],
        "amount_minor": o["amount_minor"], "currency": o["currency"].strip(), "due_day": o["due_day"],
        "remind_days_before": o["remind_days_before"], "start_date": _d(o["start_date"]), "end_date": _d(o["end_date"]),
        "status": o["status"], "notes": o["notes"], "next_due_date": _d(o["next_due_date"]), "version": o["version"],
        "created_at": _iso(o["created_at"]), "updated_at": _iso(o["updated_at"]),
    }


def occurrence_json(oc: dict, now: datetime, tz_name: str) -> dict:
    """'overdue' is derived, not stored: upcoming + due date already passed in the
    user's timezone. Storing it would need a job to flip millions of rows daily."""
    overdue = oc["status"] == "upcoming" and oc["due_date"] < local_date(now, tz_name)
    out = {
        "id": str(oc["id"]), "obligation_id": str(oc["obligation_id"]), "due_date": _d(oc["due_date"]),
        "amount_minor": oc["amount_minor"], "status": "overdue" if overdue else oc["status"],
        "paid_at": _iso(oc["paid_at"]), "paid_amount_minor": oc["paid_amount_minor"],
    }
    if "payee_name" in oc:
        out["obligation"] = {"kind": oc["kind"], "category": oc["category"],
                             "payee_name": oc["payee_name"], "currency": oc["currency"].strip()}
    return out


def notification_json(j: dict) -> dict:
    out = {
        "id": str(j["id"]), "occurrence_id": str(j["occurrence_id"]), "kind": j["kind"], "status": j["status"],
        "message": j["message"], "channels": j["delivered_channels"],
        "fire_at": _iso(j["fire_at"]), "sent_at": _iso(j["sent_at"]),
    }
    if "payee_name" in j:  # joined context, used by the UI
        out.update(payee_name=j["payee_name"], category=j["category"], due_date=_d(j["due_date"]))
    return out
