"""Shared fixtures: a fake key store, an in-code catalog, and ways to drive the app."""

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, MutableMapping
from contextlib import suppress
from dataclasses import replace
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.keys import hash_key
from app.auth.store import KeyRecord
from app.catalog import Catalog
from app.main import create_app
from app.providers.base import Capabilities, Deployment
from app.settings import Settings

SyncHandler = Callable[[httpx2.Request], httpx2.Response]
# MockTransport accepts plain or async handlers; an async one lets a test make
# the upstream slow without blocking the event loop.
Handler = SyncHandler | Callable[[httpx2.Request], Coroutine[None, None, httpx2.Response]]

DEV_KEY = "tx_test_dev_only_key_for_local_use_0000000000000000000"
AUTH = {"Authorization": f"Bearer {DEV_KEY}"}
ORG_ID = uuid.UUID(int=1)
PROJECT_ID = uuid.UUID(int=2)
KEY_ID = uuid.UUID(int=3)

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

ALL_CAPABILITIES = Capabilities(
    chat=True, streaming=True, stream_usage=True, system_messages=True, developer_role=True
)


def key_record(**overrides: Any) -> KeyRecord:
    base = KeyRecord(
        key_id=KEY_ID,
        key_prefix=DEV_KEY[:12],
        org_id=ORG_ID,
        project_id=PROJECT_ID,
        org_status="active",
        environment="development",
        task_classes=("general", "classify", "summarize"),
        scopes=frozenset({"inference"}),
        expires_at=None,
        revoked_at=None,
    )
    return replace(base, **overrides)


class FakeKeyStore:
    """Looks keys up in memory. ``fail`` and ``healthy`` simulate a database outage."""

    def __init__(self, record: KeyRecord | None = None, *, key: str = DEV_KEY) -> None:
        self.records: dict[str, KeyRecord] = {}
        if record is not None:
            self.records[hash_key(key)] = record
        self.fail = False
        self.healthy = True
        self.lookups = 0

    async def find(self, key_hash: str) -> KeyRecord | None:
        self.lookups += 1
        if self.fail:
            raise ConnectionError("database is down")
        return self.records.get(key_hash)

    async def ping(self) -> bool:
        return self.healthy


def make_deployment(alias: str = "mock-ok", **overrides: Any) -> Deployment:
    base = Deployment(
        alias=alias,
        provider_type="openai_compatible",
        base_url="http://upstream.test",
        model="upstream-model",
        capabilities=ALL_CAPABILITIES,
        connect_timeout_seconds=1,
        first_byte_timeout_seconds=2,
        stream_idle_timeout_seconds=2,
        request_deadline_seconds=5,
    )
    return replace(base, **overrides)


def make_catalog(*extra: Deployment) -> Catalog:
    default = make_deployment("mock-ok")
    return Catalog(deployments=(default, *extra), default=default)


def catalog_of(*deployments: Deployment) -> Catalog:
    """A catalog whose default is the first deployment given."""
    return Catalog(deployments=deployments, default=deployments[0])


class UpstreamLog:
    """Records every request the gateway sends upstream and answers with a response."""

    def __init__(self, response: SyncHandler) -> None:
        self.requests: list[httpx2.Request] = []
        self._response = response

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        return self._response(request)

    @property
    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(request.content) for request in self.requests]


def upstream_ok(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json=UPSTREAM_COMPLETION)


def sse_event(payload: dict[str, Any] | str) -> bytes:
    data = payload if isinstance(payload, str) else json.dumps(payload)
    return f"data: {data}\n\n".encode()


def delta_chunk(content: str) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test-1",
        "object": "chat.completion.chunk",
        "created": 1700000000,
        "model": "upstream-model",
        "choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}],
    }


USAGE_CHUNK: dict[str, Any] = {
    "id": "chatcmpl-test-1",
    "object": "chat.completion.chunk",
    "created": 1700000000,
    "model": "upstream-model",
    "choices": [],
    "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
}


def event_stream_response(body: AsyncIterator[bytes] | bytes, status: int = 200) -> httpx2.Response:
    return httpx2.Response(status, headers={"content-type": "text/event-stream"}, content=body)


GatewayFactory = Callable[..., TestClient]


@pytest.fixture
def anyio_backend() -> str:
    """Run the async tests (anyio's pytest plugin) on asyncio only."""
    return "asyncio"


@pytest.fixture
def key_store() -> FakeKeyStore:
    return FakeKeyStore(key_record())


@pytest.fixture
def gateway(key_store: FakeKeyStore) -> Iterator[GatewayFactory]:
    """Build a started gateway whose upstream is answered by ``handler``."""
    started: list[TestClient] = []

    def build(
        handler: Handler = upstream_ok,
        *,
        catalog: Catalog | None = None,
        store: FakeKeyStore | None = None,
        **settings: Any,
    ) -> TestClient:
        app = create_app(
            Settings(**settings),
            catalog=catalog or make_catalog(),
            key_store=store or key_store,
            upstream_transport=httpx2.MockTransport(handler),
        )
        client = TestClient(app, raise_server_exceptions=False)
        client.__enter__()
        started.append(client)
        return client

    yield build
    for client in started:
        client.__exit__(None, None, None)


class AsgiCall:
    """One HTTP request driven straight through the ASGI app.

    Unlike ``TestClient`` it exposes the response as it is produced, so tests can
    check that a chunk arrives before the upstream has finished, and can
    simulate a client that disconnects part-way.
    """

    def __init__(
        self,
        app: FastAPI,
        body: dict[str, Any],
        headers: dict[str, str] | None = None,
        path: str = "/v1/chat/completions",
    ) -> None:
        payload = json.dumps(body).encode()
        merged = {"content-type": "application/json", "host": "gw.test", **(headers or {})}
        merged["content-length"] = str(len(payload))
        self._payload = payload
        self._app = app
        self._scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in merged.items()],
            "client": ("127.0.0.1", 50000),
            "server": ("gw.test", 80),
        }
        self._messages: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._disconnected = asyncio.Event()
        self._sent_body = False
        self._task: asyncio.Task[None] | None = None
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.finished = False

    async def _receive(self) -> dict[str, Any]:
        if not self._sent_body:
            self._sent_body = True
            return {"type": "http.request", "body": self._payload, "more_body": False}
        await self._disconnected.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: MutableMapping[str, Any]) -> None:
        await self._messages.put(dict(message))

    async def start(self) -> "AsgiCall":
        self._task = asyncio.create_task(self._app(self._scope, self._receive, self._send))
        message = await self._next_message()
        assert message["type"] == "http.response.start", message
        self.status = message["status"]
        self.headers = {k.decode().lower(): v.decode() for k, v in message["headers"]}
        return self

    async def _next_message(self, wait: float = 3.0) -> dict[str, Any]:
        async with asyncio.timeout(wait):
            return await self._messages.get()

    async def next_chunk(self, wait: float = 3.0) -> bytes | None:
        """The next body chunk, or None when the response is complete."""
        message = await self._next_message(wait)
        assert message["type"] == "http.response.body", message
        if not message.get("more_body", False):
            self.finished = True
            return message.get("body", b"") or None
        return bytes(message["body"])

    async def read_all(self, wait: float = 5.0) -> bytes:
        parts: list[bytes] = []
        async with asyncio.timeout(wait):
            while not self.finished:
                chunk = await self.next_chunk(wait)
                if chunk:
                    parts.append(chunk)
        return b"".join(parts)

    def disconnect(self) -> None:
        self._disconnected.set()

    async def close(self) -> None:
        self.disconnect()
        if self._task is not None:
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(self._task, 3.0)


def sse_events(body: bytes) -> list[str]:
    """The ``data:`` payload of each event in an SSE body, in order."""
    text = body.decode()
    return [part[len("data: ") :] for part in text.split("\n\n") if part.startswith("data: ")]


@pytest.fixture
async def running_app(key_store: FakeKeyStore) -> AsyncIterator[Callable[..., FastAPI]]:
    """A factory for apps that are started (lifespan run) inside the test's event loop."""
    stack: list[Any] = []

    async def build(
        handler: Handler = upstream_ok,
        *,
        catalog: Catalog | None = None,
        store: FakeKeyStore | None = None,
        **settings: Any,
    ) -> FastAPI:
        app = create_app(
            Settings(**settings),
            catalog=catalog or make_catalog(),
            key_store=store or key_store,
            upstream_transport=httpx2.MockTransport(handler),
        )
        context = app.router.lifespan_context(app)
        await context.__aenter__()
        stack.append((context, app))
        return app

    yield build  # type: ignore[misc]
    for context, _app in reversed(stack):
        await context.__aexit__(None, None, None)
