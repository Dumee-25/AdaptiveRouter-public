"""Request correlation IDs for the management API (SPEC.md section 11.2).

Pure ASGI middleware rather than ``BaseHTTPMiddleware`` so it never wraps or
buffers a response body. Every response, including errors, carries
``x-tenax-request-id`` and error bodies repeat it, so a report can be matched to
a log line.
"""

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


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = new_request_id()
        scope.setdefault("state", {})["request_id"] = request_id

        async def send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message).setdefault(REQUEST_ID_HEADER, request_id)
            await send(message)

        await self.app(scope, receive, send_with_request_id)
