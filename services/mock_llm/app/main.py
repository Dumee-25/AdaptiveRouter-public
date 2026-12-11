"""mock-llm: a deterministic upstream for local development and tests.

It speaks two dialects: OpenAI-style Chat Completions (``/v1/chat/completions``)
and Anthropic-style Messages (``/v1/messages``, ``app/anthropic.py``). It is not a
Tenax data-plane component and holds no provider logic. Tenax services call it
where, in a real deployment, they would call a model provider.
"""

import hashlib
import hmac
import os
from collections.abc import Collection
from typing import Annotated

from fastapi import FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.responses import Response

from app import anthropic
from app.scenarios import resolve_scenario
from app.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ErrorBody,
    ErrorResponse,
    HealthResponse,
)
from app.stats import STATS

SERVICE_NAME = "mock-llm"
API_VERSION = "0.2.0"


def _error(message: str, *, code: str | None = None, status: int = 400) -> JSONResponse:
    body = ErrorResponse(error=ErrorBody(message=message, type="invalid_request_error", code=code))
    return JSONResponse(body.model_dump(), status_code=status)


def fingerprint(key: str) -> str:
    """A short, one-way label for a bearer key: enough to tell keys apart, useless as a key."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _configured_keys() -> tuple[str, ...]:
    raw = os.environ.get("MOCK_ACCEPTED_API_KEYS", "")
    return tuple(key.strip() for key in raw.split(",") if key.strip())


def create_app(accepted_api_keys: Collection[str] | None = None) -> FastAPI:
    """``accepted_api_keys`` (default: ``MOCK_ACCEPTED_API_KEYS``) turns on bearer checking.

    With no keys the mock accepts anything, as it always has. With keys it behaves
    like a provider: a request without an accepted key is a 401, so a test that
    sends the wrong credential, or none, sees a real upstream failure.
    """
    accepted = tuple(accepted_api_keys) if accepted_api_keys is not None else _configured_keys()
    app = FastAPI(
        title="Tenax mock-llm",
        version=API_VERSION,
        description="Deterministic OpenAI-style and Anthropic-style upstream for local "
        "development and tests.",
    )

    def accepts(presented: str | None) -> bool:
        if not accepted:
            return True
        if presented is None or not any(
            hmac.compare_digest(presented.encode(), key.encode()) for key in accepted
        ):
            STATS.unauthorized_total += 1
            return False
        label = fingerprint(presented)
        STATS.credentials[label] = STATS.credentials.get(label, 0) + 1
        return True

    def refuse_unaccepted_key(authorization: str | None) -> JSONResponse | None:
        """The provider's answer to a missing or wrong key, or None if the call may go on."""
        if accepts(_bearer(authorization)):
            return None
        return _error("Incorrect API key provided.", code="invalid_api_key", status=401)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Name the offending fields; never echo their values.
        fields = ", ".join(".".join(str(part) for part in err["loc"]) for err in exc.errors())
        return _error(f"Invalid request: {fields}")

    @app.get("/health/live", response_model=HealthResponse)
    async def live() -> HealthResponse:
        return HealthResponse(service=SERVICE_NAME, status="ok")

    @app.get("/health/ready", response_model=HealthResponse)
    async def ready() -> HealthResponse:
        return HealthResponse(service=SERVICE_NAME, status="ok")

    @app.post(
        "/v1/chat/completions",
        response_model=ChatCompletionResponse,
        responses={400: {"model": ErrorResponse}},
    )
    async def chat_completions(
        request: ChatCompletionRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Response:
        STATS.requests_total += 1
        refusal = refuse_unaccepted_key(authorization)
        if refusal is not None:
            return refusal
        scenario = resolve_scenario(request)
        if scenario is None:
            return _error(
                f"The model `{request.model}` does not exist.", code="model_not_found", status=404
            )
        return await scenario(request)

    @app.post("/v1/messages", summary="Anthropic-style Messages")
    async def messages(
        request: anthropic.MessagesRequest,
        x_api_key: Annotated[str | None, Header()] = None,
        anthropic_version: Annotated[str | None, Header()] = None,
    ) -> Response:
        STATS.requests_total += 1
        if not anthropic_version:
            return anthropic.error(
                400, "invalid_request_error", "anthropic-version: header is required"
            )
        if not accepts(x_api_key):
            return anthropic.error(401, "authentication_error", "invalid x-api-key")
        scenario = anthropic.resolve(request)
        if scenario is None:
            return anthropic.error(404, "not_found_error", f"model: {request.model}")
        return await scenario(request)

    @app.get("/v1/models", summary="List the models (what a provider check calls)")
    async def models(
        authorization: Annotated[str | None, Header()] = None,
        x_api_key: Annotated[str | None, Header()] = None,
    ) -> Response:
        # Not counted in requests_total: that counts completions, which tests assert on.
        # Either dialect's credential header is accepted, as each provider would.
        if x_api_key is not None:
            if not accepts(x_api_key):
                return anthropic.error(401, "authentication_error", "invalid x-api-key")
        else:
            refusal = refuse_unaccepted_key(authorization)
            if refusal is not None:
                return refusal
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {"id": "mock-llm-1", "object": "model", "created": 0, "owned_by": "mock-llm"}
                ],
            }
        )

    @app.get("/_mock/stats", summary="What the mock has seen (for tests)")
    async def stats() -> dict[str, int]:
        return STATS.as_dict()

    @app.get("/_mock/credentials", summary="Accepted requests by credential fingerprint")
    async def credentials() -> dict[str, int]:
        return dict(STATS.credentials)

    @app.post("/_mock/reset", summary="Zero the counters (for tests)")
    async def reset() -> dict[str, int]:
        STATS.reset()
        return STATS.as_dict()

    return app


def _bearer(header: str | None) -> str | None:
    if header is None:
        return None
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None


app = create_app()
