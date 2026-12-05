"""Delivery channel abstraction. The dispatcher only knows this interface.

Production wiring (not in this demo): the dispatcher publishes to one SQS
queue per channel; sender workers consume and call FCM/APNs (push), a WhatsApp
BSP (Gupshup/Twilio), SMS (MSG91 with DLT-registered templates, mandatory in
India) and SES (email). Per-channel queues isolate failure: an SMS provider
outage must not delay push. Provider errors are mapped to Transient vs Permanent
so retry logic stays provider-agnostic."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Protocol

from app.domain.errors import PermanentDeliveryError

log = logging.getLogger("notify")


@dataclass
class Recipient:
    user_id: str
    name: str
    phone: str | None
    email: str | None


class Notifier(Protocol):
    async def send(self, channel: str, to: Recipient, message: str, idempotency_key: str) -> None: ...


class ConsoleNotifier:
    """Dev notifier: logs instead of sending."""

    async def send(self, channel: str, to: Recipient, message: str, idempotency_key: str) -> None:
        if channel in ("sms", "whatsapp") and not to.phone:
            raise PermanentDeliveryError("no phone on file")
        log.info("[notify:%s] -> %s: %s", channel, to.name, message)
        print(f"[notify:{channel}] -> {to.name}: {message}", flush=True)


@dataclass
class FakeNotifier:
    """Test notifier: records deliveries; queue errors in fail_next to simulate outages."""
    sent: list[dict] = field(default_factory=list)
    fail_next: list[Exception] = field(default_factory=list)

    async def send(self, channel: str, to: Recipient, message: str, idempotency_key: str) -> None:
        if self.fail_next:
            raise self.fail_next.pop(0)
        self.sent.append({"channel": channel, "user_id": to.user_id, "message": message, "key": idempotency_key})
