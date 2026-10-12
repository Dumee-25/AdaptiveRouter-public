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
from app.stats import STATS

SERVICE_NAME = "mock-llm"
API_VERSION = "0.1.0"


def _error(message: str, *, code: str | None = None, status: int = 400) -> JSONResponse:
    body = ErrorResponse(error=ErrorBody(message=message, type="invalid_request_error", code=code))
    return JSONResponse(body.model_dump(), status_code=status)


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
        STATS.requests_total += 1
        scenario = resolve_scenario(request)
        if scenario is None:
            return _error(
                f"The model `{request.model}` does not exist.", code="model_not_found", status=404
            )
        return await scenario(request)

    @app.get("/_mock/stats", summary="What the mock has seen (for tests)")
    async def stats() -> dict[str, int]:
        return STATS.as_dict()

    @app.post("/_mock/reset", summary="Zero the counters (for tests)")
    async def reset() -> dict[str, int]:
        STATS.reset()
        return STATS.as_dict()

    return app


app = create_app()
