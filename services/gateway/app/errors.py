"""The gateway error contract (SPEC.md section 5.8).

Every non-streaming failure is returned as::

    {"error": {"code": ..., "message": ..., "request_id": ..., "retryable": ...}}

Every code in the section 5.8 list is defined.
Messages must never contain request content, upstream error bodies, upstream
URLs or credentials.

Once a stream has started the HTTP status can no longer change, so a failure
then is an in-stream ``data: {"error": ...}`` event with the same body and the
code ``STREAM_INTERRUPTED`` (see ``app/execution/stream.py``).
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.request_id import REQUEST_ID_HEADER, get_request_id

logger = logging.getLogger("tenax.gateway.errors")


class ErrorCode(StrEnum):
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    INVALID_REQUEST = "INVALID_REQUEST"
    UNSUPPORTED_FEATURE = "UNSUPPORTED_FEATURE"
    UNKNOWN_MODEL_ALIAS = "UNKNOWN_MODEL_ALIAS"
    POLICY_NOT_FOUND = "POLICY_NOT_FOUND"
    NO_ELIGIBLE_DEPLOYMENT = "NO_ELIGIBLE_DEPLOYMENT"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    RATE_LIMITED = "RATE_LIMITED"
    UPSTREAM_TIMEOUT = "UPSTREAM_TIMEOUT"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"
    UPSTREAM_REJECTED = "UPSTREAM_REJECTED"
    STREAM_INTERRUPTED = "STREAM_INTERRUPTED"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass(frozen=True)
class _Spec:
    http_status: int
    retryable: bool


# HTTP status mapping, following section 5.8: 400 validation, 401 auth, 403
# access, 404 unknown alias or policy, 422 no eligible deployment, 429 limits and
# budgets, 502 upstream rejected or invalid, 503 unavailable, 504 timeout. STREAM_INTERRUPTED never
# becomes an HTTP status (the response has already started); 502 is nominal.
_SPECS: dict[ErrorCode, _Spec] = {
    ErrorCode.UNAUTHORIZED: _Spec(401, retryable=False),
    ErrorCode.FORBIDDEN: _Spec(403, retryable=False),
    ErrorCode.INVALID_REQUEST: _Spec(400, retryable=False),
    ErrorCode.UNSUPPORTED_FEATURE: _Spec(400, retryable=False),
    ErrorCode.UNKNOWN_MODEL_ALIAS: _Spec(404, retryable=False),
    ErrorCode.POLICY_NOT_FOUND: _Spec(404, retryable=False),
    # Valid request, but nothing permitted can serve it under the active policy.
    # 422 rather than 503: retrying the same request changes nothing, and SDKs
    # retry 5xx automatically.
    ErrorCode.NO_ELIGIBLE_DEPLOYMENT: _Spec(422, retryable=False),
    # A hard budget cannot cover the request. Retrying changes nothing until the
    # period resets or the limit is raised, so it is not retryable.
    ErrorCode.BUDGET_EXCEEDED: _Spec(429, retryable=False),
    # The key's own rate or concurrency limit; Retry-After says when to try again.
    ErrorCode.RATE_LIMITED: _Spec(429, retryable=True),
    ErrorCode.UPSTREAM_TIMEOUT: _Spec(504, retryable=True),
    ErrorCode.UPSTREAM_UNAVAILABLE: _Spec(503, retryable=True),
    ErrorCode.UPSTREAM_REJECTED: _Spec(502, retryable=False),
    ErrorCode.STREAM_INTERRUPTED: _Spec(502, retryable=False),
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

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        http_status: int | None = None,
        retryable: bool | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.retryable = retryable
        self.headers = dict(headers) if headers else {}


def error_body(
    code: ErrorCode, message: str, request_id: str, *, retryable: bool | None = None
) -> ErrorResponse:
    spec = _SPECS[code]
    return ErrorResponse(
        error=ErrorBody(
            code=code,
            message=message,
            request_id=request_id,
            retryable=spec.retryable if retryable is None else retryable,
        )
    )


def error_response(
    request: Request,
    code: ErrorCode,
    message: str,
    *,
    http_status: int | None = None,
    retryable: bool | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    request_id = get_request_id(request)
    body = error_body(code, message, request_id, retryable=retryable)
    return JSONResponse(
        body.model_dump(mode="json"),
        status_code=http_status or _SPECS[code].http_status,
        headers={**(headers or {}), REQUEST_ID_HEADER: request_id},
    )


def _field_path(loc: tuple[int | str, ...]) -> str:
    parts = [str(part) for part in loc if part != "body"]
    return ".".join(parts) or "body"


def _count_refusal(request: Request, code: ErrorCode) -> None:
    """A request to the API refused before it was governed (metrics, section 16.1).

    A governed request's outcome is counted by the handler with its strategy, so
    it is not counted again here. Unknown paths are not requests to the API.
    """
    if not request.url.path.startswith("/v1/"):
        return
    if request.scope.get("state", {}).get("governed"):
        return
    metrics = getattr(request.app.state, "metrics", None)
    if metrics is not None:
        metrics.refused.labels(code=code.value.lower()).inc()


async def _handle_gateway_error(request: Request, exc: Exception) -> JSONResponse:
    error = cast(GatewayError, exc)  # registered for GatewayError only
    _count_refusal(request, error.code)
    return error_response(
        request,
        error.code,
        error.message,
        http_status=error.http_status,
        retryable=error.retryable,
        headers=error.headers,
    )


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    errors = cast(RequestValidationError, exc).errors()  # registered for it only
    _count_refusal(request, ErrorCode.INVALID_REQUEST)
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


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    # Unknown paths, wrong methods, and framework-raised errors. The framework's
    # own `detail` text is never passed on; only the status and, for 405, `Allow`.
    http_exc = cast(StarletteHTTPException, exc)
    status = http_exc.status_code
    if status == 404:
        message = "No such endpoint."
    elif status == 405:
        message = "Method not allowed for this endpoint."
    elif status < 500:
        message = "The request could not be processed."
    else:
        message = "Internal gateway error."
    code = ErrorCode.INVALID_REQUEST if status < 500 else ErrorCode.INTERNAL_ERROR
    return error_response(
        request, code, message, http_status=status, headers=http_exc.headers or None
    )


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.error("unhandled error", exc_info=exc)
    return error_response(request, ErrorCode.INTERNAL_ERROR, "Internal gateway error.")


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(GatewayError, _handle_gateway_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(Exception, _handle_unexpected_error)
