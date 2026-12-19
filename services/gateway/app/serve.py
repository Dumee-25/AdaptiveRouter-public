"""Run the gateway: ``python -m app.serve`` (the container's command).

One process, one application, one or two listening sockets (``app/listeners.py``):
``PORT`` (default 8080) for applications and, when ``INTERNAL_PORT`` is set, a
second one for the control plane and metrics. Both are served by the same event
loop and share every pool, so the internal port costs nothing at rest.

Shutdown is graceful and bounded (SPEC.md section 16.4): on SIGTERM the server
stops accepting connections, lets requests in progress finish for up to
``SHUTDOWN_GRACE_SECONDS``, then cancels what is left (a stream that is still open
ends as interrupted and is recorded so), and the application's shutdown flushes
the queued records and closes the HTTP and database pools.
"""

import os
import socket

import uvicorn

from app.settings import Settings


def _listen(host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(2048)
    sock.set_inheritable(True)
    return sock


def main() -> None:
    settings = Settings()
    host = os.environ.get("HOST", "0.0.0.0")  # noqa: S104 - inside a container
    port = int(os.environ.get("PORT", "8080"))
    sockets = [_listen(host, port)]
    if settings.internal_port is not None:
        if settings.internal_port == port:
            raise SystemExit("INTERNAL_PORT must differ from PORT")
        sockets.append(_listen(host, settings.internal_port))

    config = uvicorn.Config(
        "app.main:app",
        server_header=False,
        timeout_graceful_shutdown=int(settings.shutdown_grace_seconds),
        # Nothing in front of the gateway is trusted to say who the client is.
        proxy_headers=False,
    )
    server = uvicorn.Server(config)
    server.run(sockets=sockets)


if __name__ == "__main__":
    main()
