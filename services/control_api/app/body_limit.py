"""Refuse oversized request bodies (SPEC.md section 13.4: resource exhaustion).

Everything this API accepts is small JSON: a policy document, a credential, a
name. A declared ``Content-Length`` over the limit is refused before any body is
read, and a body that grows past it while being read (chunked, or a header that
lies) gets the same 413. The error is sent from here, as the gateway's limiter
does, because the framework would otherwise turn it into its own plain 400.
"""

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.errors import ErrorCode, error_response

# Far above any legitimate request here, far below anything that costs memory.
MAX_REQUEST_BYTES = 1_048_576


class BodySizeLimitMiddleware:
    def __init__(self, app: ASGIApp, *, max_bytes: int = MAX_REQUEST_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def _refuse(self, scope: Scope, receive: Receive, send: Send) -> None:
        response = error_response(
            Request(scope),
            ErrorCode.INVALID_REQUEST,
            f"The request body is larger than the {self.max_bytes} byte limit.",
            status=413,
        )
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None:
            try:
                too_big = int(declared) > self.max_bytes
            except ValueError:
                too_big = False  # a malformed header is the server's to reject
            if too_big:
                await self._refuse(scope, receive, send)
                return

        received = 0
        refused = False
        started = False

        async def limited_receive() -> Message:
            nonlocal received, refused
            if refused:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    refused = True
                    if not started:
                        await self._refuse(scope, receive, send)
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal started
            if refused:
                return  # already answered; drop whatever the application sends now
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        await self.app(scope, limited_receive, guarded_send)
