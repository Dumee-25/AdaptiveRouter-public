from collections.abc import Callable, Iterator
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.settings import Settings

Handler = Callable[[httpx2.Request], httpx2.Response]
GatewayFactory = Callable[..., TestClient]

UPSTREAM_COMPLETION: dict[str, Any] = {
    "id": "chatcmpl-test-1",
    "object": "chat.completion",
    "created": 1700000000,
    "model": "upstream-model",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "hello from the upstream"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
}

VALID_REQUEST: dict[str, Any] = {
    "model": "tenax/auto",
    "messages": [{"role": "user", "content": "Say hello."}],
}


class UpstreamLog:
    """Records every request the gateway sends upstream and answers with a response."""

    def __init__(self, response: Callable[[httpx2.Request], httpx2.Response]) -> None:
        self.requests: list[httpx2.Request] = []
        self._response = response

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self._response(request)


def upstream_ok(request: httpx2.Request) -> httpx2.Response:
    if request.url.path == "/health/ready":
        return httpx2.Response(200, json={"service": "mock-llm", "status": "ok"})
    return httpx2.Response(200, json=UPSTREAM_COMPLETION)


@pytest.fixture
def gateway() -> Iterator[GatewayFactory]:
    """Build a started gateway whose upstream is answered by ``handler``."""
    started: list[TestClient] = []

    def build(handler: Handler, **settings: Any) -> TestClient:
        app = create_app(Settings(**settings), upstream_transport=httpx2.MockTransport(handler))
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        started.append(client)
        return client

    yield build
    for client in started:
        client.__exit__(None, None, None)


@pytest.fixture
def anyio_backend() -> str:
    """Run the async tests (anyio's pytest plugin) on asyncio only."""
    return "asyncio"
