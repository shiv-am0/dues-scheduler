"""Every error the API returns on purpose. A global handler renders them as:
    {"error": {"code": "...", "message": "...", "details": ..., "request_id": "..."}}
Clients switch on `code` (stable); `message` is for humans and may change."""

from typing import Any


class AppError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


def validation(details: Any) -> AppError:
    return AppError(400, "VALIDATION_ERROR", "Request validation failed", details)


def unauthenticated() -> AppError:
    return AppError(401, "UNAUTHENTICATED", "Missing or invalid bearer token")


def not_found(what: str) -> AppError:
    # 404 (not 403) for other users' resources: don't leak that an id exists.
    return AppError(404, "NOT_FOUND", f"{what} not found")


def version_conflict(current: int) -> AppError:
    return AppError(409, "VERSION_CONFLICT", "Resource was modified by another request; refetch and retry",
                    {"current_version": current})


def conflict(code: str, message: str) -> AppError:
    return AppError(409, code, message)


def idempotency_mismatch() -> AppError:
    return AppError(422, "IDEMPOTENCY_KEY_REUSED", "Idempotency-Key was already used with a different request body")


def business_rule(code: str, message: str, details: Any = None) -> AppError:
    return AppError(422, code, message, details)


# Errors from notification providers, split by whether retrying can help.
class TransientDeliveryError(Exception):
    """Timeout, 5xx, 429 -> retry with backoff."""


class PermanentDeliveryError(Exception):
    """Invalid device token, unsubscribed number -> never retry."""
