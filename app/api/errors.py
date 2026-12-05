"""One error envelope for every failure:
    {"error": {"code", "message", "details", "request_id"}}

  400 VALIDATION_ERROR / INVALID_JSON  request shape is wrong (FastAPI's default 422 is remapped
                                       so that 422 means only "valid shape, broken business rule")
  401 UNAUTHENTICATED                  missing/forged token
  404 NOT_FOUND / ROUTE_NOT_FOUND      includes other users' resources (no existence leak)
  409 VERSION_CONFLICT / INVALID_STATE optimistic-lock failure, illegal state transition
  413 PAYLOAD_TOO_LARGE
  422 business rule codes              INVALID_OBLIGATION, LIMIT_EXCEEDED, IDEMPOTENCY_KEY_REUSED ...
  500 INTERNAL                         logged with request_id; no internals leaked"""

from __future__ import annotations

import logging
import uuid

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from app.domain.errors import AppError

log = logging.getLogger("api")
MAX_BODY_BYTES = 16 * 1024  # reminders are tiny; reject junk early


def _envelope(request: Request, status: int, code: str, message: str, details=None) -> JSONResponse:
    rid = getattr(request.state, "request_id", None)
    return JSONResponse(status_code=status, headers={"x-request-id": rid or ""},
                        content={"error": {"code": code, "message": message, "details": details, "request_id": rid}})


def install(app: FastAPI) -> None:
    @app.middleware("http")
    async def request_id_and_size(request: Request, call_next):
        request.state.request_id = request.headers.get("x-request-id") or str(uuid.uuid4())
        if int(request.headers.get("content-length") or 0) > MAX_BODY_BYTES:
            return _envelope(request, 413, "PAYLOAD_TOO_LARGE", f"Body exceeds {MAX_BODY_BYTES} bytes")
        response = await call_next(request)
        response.headers["x-request-id"] = request.state.request_id
        return response

    @app.exception_handler(AppError)
    async def app_error(request: Request, e: AppError):
        return _envelope(request, e.status, e.code, e.message, e.details)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, e: RequestValidationError):
        issues = e.errors()
        if any(i["type"] == "json_invalid" for i in issues):
            return _envelope(request, 400, "INVALID_JSON", "Body is not valid JSON")
        details = [{"path": ".".join(str(p) for p in i["loc"][1:]) or i["loc"][0], "message": i["msg"]} for i in issues]
        return _envelope(request, 400, "VALIDATION_ERROR", "Request validation failed", details)

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, e: HTTPException):
        code = {404: "ROUTE_NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}.get(e.status_code, "HTTP_ERROR")
        return _envelope(request, e.status_code, code, str(e.detail))

    @app.exception_handler(Exception)
    async def unhandled(request: Request, e: Exception):
        log.exception("unhandled error request_id=%s", request.state.request_id)
        return _envelope(request, 500, "INTERNAL", "Something went wrong")
