"""Two listeners, one application (ADR 0033).

The gateway accepts connections on two ports: the *public* port applications
call, and an *internal* port for the control plane (``/internal/...``: provider
verification and Tenax Lab) and for Prometheus (``/metrics``). Only the public port
is published; the internal one is reachable on the private network only, so the
internal routes no longer share a port with the internet and the bearer token is
no longer their only boundary.

Which port a request came in on is the local address of its connection
(``scope["server"]``), which the server sets and a client cannot change. A path
asked for on the wrong listener is answered exactly as an unknown path is, so the
public port does not reveal that the internal routes exist.

Without ``INTERNAL_PORT`` there is one listener: the internal routes stay on it,
behind their token, as before, and ``/metrics`` does not exist (it has no token).
"""

from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from app.errors import ErrorCode, error_response

INTERNAL_PREFIX = "/internal/"
METRICS_PATH = "/metrics"
# Liveness and readiness answer on both listeners (orchestrators probe either).
_SHARED_PREFIX = "/health/"


def is_internal_path(path: str) -> bool:
    return path.startswith(INTERNAL_PREFIX) or path == METRICS_PATH


class ListenerSeparationMiddleware:
    def __init__(self, app: ASGIApp, *, internal_port: int | None) -> None:
        self.app = app
        self.internal_port = internal_port

    def _allowed(self, scope: Scope) -> bool:
        path: str = scope.get("path", "")
        if self.internal_port is None:
            return path != METRICS_PATH
        server = scope.get("server")
        on_internal = server is not None and server[1] == self.internal_port
        if is_internal_path(path):
            return on_internal
        # The internal listener serves the control plane and health, nothing else.
        return not on_internal or path.startswith(_SHARED_PREFIX)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self._allowed(scope):
            await self.app(scope, receive, send)
            return
        response = error_response(
            Request(scope), ErrorCode.INVALID_REQUEST, "No such endpoint.", http_status=404
        )
        await response(scope, receive, send)
