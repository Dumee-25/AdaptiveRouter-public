"""Reject oversized request bodies (SPEC.md section 13.4: resource exhaustion).

Pure ASGI middleware. A declared ``Content-Length`` over the limit is refused
before any body is read. A body that grows past it while being read (a chunked
upload, or a lying header) gets the same 413 response, sent from here.

The error is sent by this middleware rather than raised from ``receive``
because FastAPI turns any exception raised while it reads the body into its own
plain 400, which would hide the real status and the gateway's error envelope.
After responding, the app is told the client disconnected and anything it then
tries to send is dropped.
"""

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.errors import ErrorCode, error_response


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        self.app = app
        self.max_bytes = max_bytes

    def _too_large(self, scope: Scope) -> Response:
        return error_response(
            Request(scope),
            ErrorCode.INVALID_REQUEST,
            f"The request body is larger than the {self.max_bytes} byte limit.",
            http_status=413,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None:
            try:
                too_big = int(declared) > self.max_bytes
            except ValueError:
                too_big = False  # malformed header: the server rejects it, not us
            if too_big:
                await self._too_large(scope)(scope, receive, send)
                return

        received = 0
        refused = False
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received, refused
            if refused:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    refused = True
                    if not response_started:
                        await self._too_large(scope)(scope, receive, send)
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            if refused:
                return  # we have already answered; drop whatever the app sends now
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        await self.app(scope, limited_receive, guarded_send)
