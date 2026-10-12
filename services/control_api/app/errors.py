"""The management API's error contract (SPEC.md section 11.2).

Every failure is the same envelope the gateway uses, so a client handles both
planes alike::

    {"error": {"code": ..., "message": ..., "request_id": ..., "retryable": ...}}

Two rules matter more than the shape:

- **Existence is not revealed across tenants.** A resource that belongs to
  another organization is ``NOT_FOUND``, exactly as one that does not exist.
  ``FORBIDDEN`` is only ever said to a member of the organization, about an
  action their role does not permit.
- **Messages carry no input.** Validation errors name fields and constraints, never
  the value a caller sent: it may be a credential.
"""

import logging
from collections.abc import Mapping
from enum import StrEnum
from typing import cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.request_id import REQUEST_ID_HEADER, get_request_id

logger = logging.getLogger("tenax.control_api.errors")


class ErrorCode(StrEnum):
    UNAUTHORIZED = "UNAUTHORIZED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    INVALID_REQUEST = "INVALID_REQUEST"
    CONFLICT = "CONFLICT"
    RATE_LIMITED = "RATE_LIMITED"
    UNAVAILABLE = "UNAVAILABLE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


_STATUS: dict[ErrorCode, tuple[int, bool]] = {
    ErrorCode.UNAUTHORIZED: (401, False),
    ErrorCode.FORBIDDEN: (403, False),
    ErrorCode.NOT_FOUND: (404, False),
    ErrorCode.INVALID_REQUEST: (400, False),
    ErrorCode.CONFLICT: (409, False),
    ErrorCode.RATE_LIMITED: (429, True),
    ErrorCode.UNAVAILABLE: (503, True),
    ErrorCode.INTERNAL_ERROR: (500, False),
}


class ErrorBody(BaseModel):
    code: ErrorCode
    message: str
    request_id: str
    retryable: bool


class ErrorResponse(BaseModel):
    error: ErrorBody


class ApiError(Exception):
    """An expected failure with a code from the contract. Raise it from any handler."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.headers = dict(headers) if headers else {}


def not_found(what: str = "resource") -> ApiError:
    return ApiError(ErrorCode.NOT_FOUND, f"No such {what}.")


def forbidden(message: str = "Your role does not permit this.") -> ApiError:
    return ApiError(ErrorCode.FORBIDDEN, message)


def error_response(
    request: Request,
    code: ErrorCode,
    message: str,
    *,
    status: int | None = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    default_status, retryable = _STATUS[code]
    request_id = get_request_id(request)
    body = ErrorResponse(
        error=ErrorBody(code=code, message=message, request_id=request_id, retryable=retryable)
    )
    return JSONResponse(
        body.model_dump(mode="json"),
        status_code=status or default_status,
        headers={**(headers or {}), REQUEST_ID_HEADER: request_id},
    )


def _field_path(loc: tuple[int | str, ...]) -> str:
    parts = [str(part) for part in loc if part not in ("body", "query", "path")]
    return ".".join(parts) or "body"


async def _handle_api_error(request: Request, exc: Exception) -> JSONResponse:
    error = cast(ApiError, exc)  # registered for ApiError only
    return error_response(request, error.code, error.message, headers=error.headers)


async def _handle_validation_error(request: Request, exc: Exception) -> JSONResponse:
    errors = cast(RequestValidationError, exc).errors()  # registered for it only
    if any(err["type"] == "json_invalid" for err in errors):
        return error_response(request, ErrorCode.INVALID_REQUEST, "The body is not valid JSON.")
    detail = "; ".join(f"{_field_path(err['loc'])}: {err['msg']}" for err in errors)
    return error_response(request, ErrorCode.INVALID_REQUEST, f"Invalid request. {detail}")


async def _handle_http_exception(request: Request, exc: Exception) -> JSONResponse:
    # Unknown paths, wrong methods, framework-raised errors: never the framework's own text.
    http_exc = cast(StarletteHTTPException, exc)
    status = http_exc.status_code
    if status == 404:
        code, message = ErrorCode.NOT_FOUND, "No such endpoint."
    elif status == 405:
        code, message = ErrorCode.INVALID_REQUEST, "Method not allowed for this endpoint."
    elif status < 500:
        code, message = ErrorCode.INVALID_REQUEST, "The request could not be processed."
    else:
        code, message = ErrorCode.INTERNAL_ERROR, "Internal error."
    return error_response(request, code, message, status=status, headers=http_exc.headers or None)


async def _handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    logger.error("unhandled error", exc_info=exc)
    return error_response(request, ErrorCode.INTERNAL_ERROR, "Internal error.")


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(StarletteHTTPException, _handle_http_exception)
    app.add_exception_handler(ApiError, _handle_api_error)
    app.add_exception_handler(RequestValidationError, _handle_validation_error)
    app.add_exception_handler(Exception, _handle_unexpected_error)


# Documented on every authenticated route, so the contract is in the OpenAPI document.
COMMON_ERRORS: dict[int | str, dict[str, object]] = {
    400: {"model": ErrorResponse, "description": "Invalid request"},
    401: {"model": ErrorResponse, "description": "Not signed in, or the session has expired"},
    403: {"model": ErrorResponse, "description": "The role does not permit this, or CSRF failed"},
    404: {"model": ErrorResponse, "description": "No such resource (or not yours)"},
}
