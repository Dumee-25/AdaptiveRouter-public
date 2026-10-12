"""mock-llm: a deterministic OpenAI-style upstream for local development and tests.

It is not a Tenax data-plane component and holds no provider logic. Tenax
services call it where, in a real deployment, they would call a model provider.
"""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.responses import Response

from app.scenarios import resolve_scenario
from app.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ErrorBody,
    ErrorResponse,
    HealthResponse,
)

SERVICE_NAME = "mock-llm"
API_VERSION = "0.1.0"


def _error(message: str, *, code: str | None = None) -> JSONResponse:
    body = ErrorResponse(error=ErrorBody(message=message, type="invalid_request_error", code=code))
    return JSONResponse(body.model_dump(), status_code=400)


def create_app() -> FastAPI:
    app = FastAPI(
        title="Tenax mock-llm",
        version=API_VERSION,
        description="Deterministic OpenAI-style upstream for local development and tests.",
    )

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
    async def chat_completions(request: ChatCompletionRequest) -> Response:
        if request.stream:
            return _error(
                "Streaming is not implemented in mock-llm yet.", code="stream_not_supported"
            )
        scenario = resolve_scenario(request)
        return await scenario(request)

    return app


app = create_app()
