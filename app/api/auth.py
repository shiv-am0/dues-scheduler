"""Stand-in for real auth. In production: phone-OTP login via Firebase Auth /
Cognito; the API verifies the provider's JWT (cached JWKS) and maps it to a
user_id. Here: token = "<user_id>.<HMAC-SHA256(user_id)>", issued at signup.
Stateless, so any API replica verifies it without a DB/session lookup."""

from __future__ import annotations

import base64
import hashlib
import hmac
import uuid

from fastapi import Depends, Request

from app.domain import errors


def issue_token(user_id: str, secret: str) -> str:
    sig = hmac.new(secret.encode(), user_id.encode(), hashlib.sha256).digest()
    return f"{user_id}.{base64.urlsafe_b64encode(sig).rstrip(b'=').decode()}"


def verify_token(header: str | None, secret: str) -> str | None:
    if not header or not header.startswith("Bearer "):
        return None
    token = header[7:]
    user_id, _, _ = token.rpartition(".")
    try:
        uuid.UUID(user_id)
    except ValueError:
        return None
    return user_id if hmac.compare_digest(issue_token(user_id, secret), token) else None


def current_user(request: Request) -> str:
    user_id = verify_token(request.headers.get("authorization"), request.app.state.deps.cfg.auth_secret)
    if not user_id:
        raise errors.unauthenticated()
    return user_id


CurrentUser = Depends(current_user)
