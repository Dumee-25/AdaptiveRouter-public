"""Gateway-generated request IDs (SPEC.md section 5.5).

Pure ASGI middleware rather than ``BaseHTTPMiddleware``: the latter wraps the
response body, which is a poor fit for the SSE relay Phase 1 adds.
"""

import time
import uuid

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "x-tenax-request-id"


def new_request_id() -> str:
    return f"req_{uuid.uuid4().hex}"


def get_request_id(request: Request) -> str:
    request_id: str | None = request.scope.get("state", {}).get("request_id")
    return request_id or new_request_id()


def received_at(request: Request, *, default: float) -> float:
    """When the request reached the gateway (``time.monotonic()``), for overhead metrics."""
    value = request.scope.get("state", {}).get("received_at")
    return value if isinstance(value, float) else default


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = new_request_id()
        state = scope.setdefault("state", {})
        state["request_id"] = request_id
        state["received_at"] = time.monotonic()

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).setdefault(REQUEST_ID_HEADER, request_id)
            await send(message)

        await self.app(scope, receive, send_with_request_id)
