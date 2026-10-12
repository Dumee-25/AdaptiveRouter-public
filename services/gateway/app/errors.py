"""The gateway error contract (SPEC.md section 5.8).

Every non-streaming failure is returned as::

    {"error": {"code": ..., "message": ..., "request_id": ..., "retryable": ...}}

Only the codes this build can actually produce are defined here; later phases
add the rest of the section 5.8 list (UNAUTHORIZED, BUDGET_EXCEEDED, ...).
Messages must never contain request content, upstream error bodies, upstream
URLs or credentials.
"""

import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.request_id import REQUEST_ID_HEADER, get_request_id

logger = logging.getLogger("tenax.gateway.errors")


class ErrorCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"
    UNSUPPORTED_FEATURE = "UNSUPPORTED_FEATURE"
    UNKNOWN_MODEL_ALIAS = "UNKNOWN_MODEL_ALIAS"
    UPSTREAM_TIMEOUT = "UPSTREAM_TIMEOUT"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    UPSTREAM_REJECTED = "UPSTREAM_REJECTED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(frozen=True)
class _Spec:
    http_status: int
    retryable: bool


# HTTP status mapping, following section 5.8: 400 validation, 404 unknown alias,
# 502 upstream rejected or invalid, 503 unavailable, 504 timeout.
_SPECS: dict[ErrorCode, _Spec] = {
    ErrorCode.INVALID_REQUEST: _Spec(400, retryable=False),
    ErrorCode.UNSUPPORTED_FEATURE: _Spec(400, retryable=False),
    ErrorCode.UNKNOWN_MODEL_ALIAS: _Spec(404, retryable=False),
    ErrorCode.UPSTREAM_TIMEOUT: _Spec(504, retryable=True),
    ErrorCode.UPSTREAM_UNAVAILABLE: _Spec(503, retryable=True),
    ErrorCode.UPSTREAM_REJECTED: _Spec(502, retryable=False),
    ErrorCode.INTERNAL_ERROR: _Spec(500, retryable=False),
}


class ErrorBody(BaseModel):
    code: ErrorCode
    message: str
    request_id: str
    retryable: bool


class ErrorResponse(BaseModel):
    error: ErrorBody


class GatewayError(Exception):
    """An error with a code from the gateway contract. Raise it from any handler."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def error_response(request: Request, code: ErrorCode, message: str) -> JSONResponse:
    spec = _SPECS[code]
    request_id = get_request_id(request)
    body = ErrorResponse(
        error=ErrorBody(code=code, message=message, request_id=request_id, retryable=spec.retryable)
    )
    return JSONResponse(
        body.model_dump(mode="json"),
        status_code=spec.http_status,
        headers={REQUEST_ID_HEADER: request_id},
    )


def _field_path(loc: tuple[int | str, ...]) -> str:
    parts = [str(part) for part in loc if part != "body"]
    return ".".join(parts) or "body"


async def _handle_gateway_error(request: Request, exc: Exception) -> JSONResponse:
    error = cast(GatewayError, exc)  # registered for GatewayError only
    return error_response(request, error.code, error.message)


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    errors = cast(RequestValidationError, exc).errors()  # registered for it only
    # Report field names and Pydantic's own messages. Never echo `input`: it is
    # the caller's request content, which this service does not log or return.
    if any(err["type"] == "json_invalid" for err in errors):
        return error_response(
            request, ErrorCode.INVALID_REQUEST, "The request body is not valid JSON."
        )
    unsupported = [err for err in errors if err["type"] == "extra_forbidden"]
    invalid = [err for err in errors if err["type"] != "extra_forbidden"]
    if invalid:
        detail = "; ".join(f"{_field_path(err['loc'])}: {err['msg']}" for err in invalid)
        return error_response(request, ErrorCode.INVALID_REQUEST, f"Invalid request. {detail}")
    fields = ", ".join(sorted({_field_path(err["loc"]) for err in unsupported}))
    return error_response(
        request,
        ErrorCode.UNSUPPORTED_FEATURE,
        f"Unsupported parameter(s): {fields}. This gateway accepts only the documented "
        "Chat Completions subset; unsupported parameters are rejected, not ignored.",
    )


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.error("unhandled error", exc_info=exc)
    return error_response(request, ErrorCode.INTERNAL_ERROR, "Internal gateway error.")


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(GatewayError, _handle_gateway_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(Exception, _handle_unexpected_error)
