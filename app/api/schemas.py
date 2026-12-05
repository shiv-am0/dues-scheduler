"""Request validation, in two layers:
  1. Shape (Pydantic): types, ranges, formats; unknown fields rejected
     (extra='forbid') so a client typo like "dueday" fails loudly instead of
     being silently ignored. Integers are strict: "8000" or 8000.5 are rejected.
  2. Rules (validate_obligation_rules): cross-field business rules, run on the
     MERGED state so a PATCH can't sneak an invalid combination through."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, EmailStr, Field, StrictInt, StringConstraints, model_validator

from app.domain import errors
from app.domain.recurrence import is_valid_timezone

CATEGORIES: dict[str, tuple[str, ...]] = {
    "salary": ("cook", "cleaner", "driver", "dog_walker", "other"),
    "bill": ("rent", "electricity", "other"),
}
Channel = Literal["push", "sms", "whatsapp", "email"]
MAX_AMOUNT_MINOR = 1_00_00_000_00  # Rs 1 crore in paise: sanity cap against fat-finger input


def _check_tz(v: str) -> str:
    if not is_valid_timezone(v):
        raise ValueError("Unknown IANA timezone, e.g. Asia/Kolkata")
    return v


TimeZone = Annotated[str, AfterValidator(_check_tz)]
HHMM = Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$", description="24h local time HH:MM")]
Phone = Annotated[str, Field(pattern=r"^\+[1-9]\d{7,14}$", description="E.164, e.g. +919812345678")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Category = Annotated[str, StringConstraints(strip_whitespace=True, to_lower=True, max_length=30)]
Amount = Annotated[StrictInt, Field(gt=0, le=MAX_AMOUNT_MINOR, description="minor units (paise)")]
DueDay = Annotated[StrictInt, Field(ge=1, le=31, description="31 = last day of month")]
Offsets = Annotated[list[Annotated[StrictInt, Field(ge=0, le=15)]], Field(min_length=1, max_length=3)]
Notes = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
Currency = Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NonEmptyPatch(Strict):
    @model_validator(mode="after")
    def _not_empty(self):
        if not self.model_fields_set:
            raise ValueError("Body must contain at least one field")
        return self


# ---------- users ----------
class CreateUser(Strict):
    name: Name
    phone: Phone | None = None
    email: EmailStr | None = None
    timezone: TimeZone = "Asia/Kolkata"
    reminder_time: HHMM = "09:00"
    channels: Annotated[list[Channel], Field(min_length=1, max_length=4)] = ["push"]


class UpdateUser(NonEmptyPatch):
    name: Name | None = None
    phone: Phone | None = None
    email: EmailStr | None = None
    timezone: TimeZone | None = None
    reminder_time: HHMM | None = None
    channels: Annotated[list[Channel], Field(min_length=1, max_length=4)] | None = None


def validate_user_rules(u: dict) -> None:
    issues = []
    if {"sms", "whatsapp"} & set(u["channels"]) and not u.get("phone"):
        issues.append({"path": "phone", "message": "Add a phone number to get SMS or WhatsApp reminders"})
    if "email" in u["channels"] and not u.get("email"):
        issues.append({"path": "email", "message": "Add an email address to get email reminders"})
    if issues:
        raise errors.business_rule("INVALID_CHANNELS", "Channel configuration is invalid", issues)


# ---------- obligations ----------
class CreateObligation(Strict):
    kind: Literal["salary", "bill"]
    category: Category
    payee_name: Name
    amount_minor: Amount | None = None     # None = variable amount (e.g. electricity)
    currency: Currency = "INR"
    due_day: DueDay
    remind_days_before: Offsets = [3, 0]
    start_date: date | None = None         # defaults to "today" in the user's timezone
    end_date: date | None = None
    notes: Notes | None = None


class UpdateObligation(NonEmptyPatch):
    kind: Literal["salary", "bill"] | None = None
    category: Category | None = None
    payee_name: Name | None = None
    amount_minor: Amount | None = None
    currency: Currency | None = None
    due_day: DueDay | None = None
    remind_days_before: Offsets | None = None
    start_date: date | None = None
    end_date: date | None = None
    notes: Notes | None = None
    status: Literal["active", "paused"] | None = None

    @model_validator(mode="after")
    def _no_null_for_required(self):
        # PATCH semantics: omitted = keep, null = clear. Only some fields may be cleared.
        for f in ("kind", "category", "payee_name", "currency", "due_day", "remind_days_before", "start_date", "status"):
            if f in self.model_fields_set and getattr(self, f) is None:
                raise ValueError(f"{f} cannot be null")
        return self


def validate_obligation_rules(o: dict) -> None:
    issues = []
    allowed = CATEGORIES[o["kind"]]
    if o["category"] not in allowed:
        issues.append({"path": "category", "message": f"For a {o['kind']}, category must be one of: {', '.join(allowed)}"})
    # Salaries are fixed; bills like electricity vary month to month, so amount is optional.
    if o["kind"] == "salary" and o["amount_minor"] is None:
        issues.append({"path": "amount_minor", "message": "Salaries need an amount (only bills can vary month to month)"})
    if len(set(o["remind_days_before"])) != len(o["remind_days_before"]):
        issues.append({"path": "remind_days_before", "message": "Each reminder can only be picked once"})
    if o["end_date"] and o["end_date"] < o["start_date"]:
        issues.append({"path": "end_date", "message": "End date must be on or after the start date"})
    if issues:
        raise errors.business_rule("INVALID_OBLIGATION", "Obligation violates business rules", issues)


class ListObligationsQuery(Strict):
    kind: Literal["salary", "bill"] | None = None
    status: Literal["active", "paused"] | None = None
    limit: int = Field(20, ge=1, le=100)
    cursor: UUID | None = None


# ---------- occurrences ----------
class ListOccurrencesQuery(Strict):
    from_: date | None = Field(None, alias="from")
    to: date | None = None
    status: Literal["upcoming", "overdue", "paid", "skipped"] | None = None
    limit: int = Field(100, ge=1, le=200)

    @model_validator(mode="after")
    def _range(self):
        if self.from_ and self.to and self.from_ > self.to:
            raise ValueError("from must be <= to")
        return self


class MarkPaid(Strict):
    paid_amount_minor: Amount | None = None
    paid_at: AwareDatetime | None = None  # timezone required: naive times are ambiguous


class Snooze(Strict):
    hours: Annotated[StrictInt, Field(ge=1, le=72)] = 24


class DevTick(Strict):
    now: AwareDatetime | None = None
