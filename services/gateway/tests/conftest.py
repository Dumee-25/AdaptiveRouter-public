"""Shared fixtures: a fake key store, an in-code catalog, and ways to drive the app."""

import asyncio
import json
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Callable,
    Collection,
    Coroutine,
    Iterator,
    Mapping,
    MutableMapping,
    Sequence,
)
from contextlib import suppress
from dataclasses import replace
from decimal import Decimal
from typing import Any

import httpx2
import pytest
from adaptive_router import (
    Candidate,
    CapabilityProfile,
    EvaluationSetInfo,
    LatencyPrior,
    OutputTokenStats,
    PolicyDocument,
    QualityResult,
    RateCard,
    document_hash,
    parse_policy,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tenax_security.virtual_keys import hash_key

from app.auth.store import KeyRecord
from app.catalog import Catalog
from app.main import create_app
from app.providers.base import Capabilities, Deployment
from app.routing.recorder import OutputObservation, ServedDecision, ShadowDecisionRecord
from app.routing.snapshot import LoadedPolicy, PolicyRef, RoutingSnapshot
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


def candidate_for(deployment: Deployment, **overrides: Any) -> Candidate:
    """What the router is told about a test deployment: priced, timed and verified-enough."""
    caps = deployment.capabilities
    base = Candidate(
        alias=deployment.alias,
        provider="mock",
        capabilities=CapabilityProfile(
            chat=caps.chat,
            streaming=caps.streaming,
            system_messages=caps.system_messages,
            developer_role=caps.developer_role,
        ),
        region="eu-west",
        region_verified=True,
        rate_card=RateCard("USD", Decimal("0.10"), Decimal("0.40"), "admin_declared", False),
        latency=LatencyPrior(100, Decimal("1"), "admin_declared", False),
        reliability=0.95,
    )
    return replace(base, **overrides)


def catalog_of(
    *deployments: Deployment, candidates: Mapping[str, Candidate] | None = None
) -> Catalog:
    """A catalog of deployments, each with a default candidate profile.

    ``candidates`` replaces the profile of the aliases it names.
    """
    built = {d.alias: candidate_for(d) for d in deployments}
    return Catalog(deployments=deployments, candidates={**built, **(candidates or {})})


def make_catalog(*extra: Deployment) -> Catalog:
    return catalog_of(make_deployment("mock-ok"), *extra)


# --- policies and routing state ---------------------------------------------------------


def policy_document(aliases: Sequence[str], **overrides: Any) -> PolicyDocument:
    """A valid policy over ``aliases``: ``priority`` in the order given, by default.

    ``overrides`` replace top-level sections (``routing``, ``constraints``...).
    """
    raw: dict[str, Any] = {
        "schema_version": 1,
        "name": "test-policy",
        "routing": {
            "strategy": "priority",
            "allowed_model_aliases": list(aliases),
            "priority_order": list(aliases),
            "output_token_estimate": {
                "source": "rolling_average",
                "min_samples": 5,
                "default_output_tokens": 100,
                "max_output_tokens_bound": 1024,
            },
        },
        "constraints": {
            "max_estimated_request_cost_usd": "1.00",
            "deadline_ms": 25000,
            "provider_allowlist": ["mock"],
            "unknown_price_behavior": "reject",
            "quality_gates": [],
        },
        "reliability": {
            "max_total_attempts": 1,
            "retry_transient_statuses": [],
            "fallback_before_first_byte": False,
            "fallback_after_first_byte": False,
            "timeout_connect_ms": 3000,
            "timeout_first_byte_ms": 12000,
        },
    }
    raw.update(overrides)
    document, report = parse_policy(raw)
    assert document is not None, report
    return document


def loaded(document: PolicyDocument, *, version: int = 1) -> LoadedPolicy:
    namespace = uuid.UUID(int=0xA11CE)
    ref = PolicyRef(
        policy_id=uuid.uuid5(namespace, document.name),
        version_id=uuid.uuid5(namespace, f"{document.name}@{version}"),
        name=document.name,
        version=version,
        document_hash=document_hash(document),
    )
    return LoadedPolicy(ref, document)


class FakeRoutingStore:
    """Serves routing state from memory. ``fail`` and ``healthy`` simulate a database outage."""

    def __init__(
        self,
        default: PolicyDocument | None,
        *,
        named: Mapping[str, PolicyDocument] | None = None,
        shadow: PolicyDocument | None = None,
        evaluation_sets: Mapping[str, EvaluationSetInfo] | None = None,
        quality_results: Collection[QualityResult] = (),
        output_stats: OutputTokenStats | None = None,
    ) -> None:
        self.default = default
        self.named = dict(named or {})
        self.shadow = shadow
        self.evaluation_sets = dict(evaluation_sets or {})
        self.quality_results = tuple(quality_results)
        self.output_stats = output_stats or OutputTokenStats()
        self.fail = False
        self.healthy = True
        self.requests: list[tuple[uuid.UUID, str | None, str]] = []

    async def snapshot(
        self, project_id: uuid.UUID, *, policy_name: str | None, task_class: str
    ) -> RoutingSnapshot:
        self.requests.append((project_id, policy_name, task_class))
        if self.fail:
            raise ConnectionError("database is down")
        document = self.named.get(policy_name) if policy_name else self.default
        sets = {n: s for n, s in self.evaluation_sets.items() if s.task_class == task_class}
        return RoutingSnapshot(
            served=None if document is None else loaded(document),
            shadow=None if self.shadow is None else loaded(self.shadow),
            evaluation_sets=sets,
            quality_results=tuple(r for r in self.quality_results if r.evaluation_set in sets),
            output_stats=self.output_stats,
        )

    async def ping(self) -> bool:
        return self.healthy


class RecordingWriter:
    """Collects what the recorder would have written."""

    def __init__(self) -> None:
        self.served: list[ServedDecision] = []
        self.shadow: list[ShadowDecisionRecord] = []
        self.observations: list[OutputObservation] = []
        self.fail = False

    async def write_served(self, record: ServedDecision) -> None:
        if self.fail:
            raise ConnectionError("database is down")
        self.served.append(record)

    async def write_shadow(self, record: ShadowDecisionRecord) -> None:
        if self.fail:
            raise ConnectionError("database is down")
        self.shadow.append(record)

    async def observe_output(self, observation: OutputObservation) -> None:
        if self.fail:
            raise ConnectionError("database is down")
        self.observations.append(observation)


def wait_until(condition: Callable[[], bool], *, seconds: float = 3.0) -> None:
    """Poll for something the recorder does off the request (sync tests)."""
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the recorder")
        time.sleep(0.01)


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
def writer() -> RecordingWriter:
    return RecordingWriter()


def default_routing_store(catalog: Catalog) -> FakeRoutingStore:
    """A policy that routes to the catalog's first deployment, as before routing existed."""
    return FakeRoutingStore(policy_document([d.alias for d in catalog.deployments]))


@pytest.fixture
def gateway(key_store: FakeKeyStore, writer: RecordingWriter) -> Iterator[GatewayFactory]:
    """Build a started gateway whose upstream is answered by ``handler``.

    The routing state is ``routing`` if given, otherwise a ``priority`` policy over
    the catalog in the order it lists its deployments.
    """
    started: list[TestClient] = []

    def build(
        handler: Handler = upstream_ok,
        *,
        catalog: Catalog | None = None,
        store: FakeKeyStore | None = None,
        routing: FakeRoutingStore | None = None,
        **settings: Any,
    ) -> TestClient:
        chosen = catalog or make_catalog()
        app = create_app(
            Settings(**settings),
            catalog=chosen,
            key_store=store or key_store,
            routing_store=routing or default_routing_store(chosen),
            decision_writer=writer,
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
async def running_app(
    key_store: FakeKeyStore, writer: RecordingWriter
) -> AsyncIterator[Callable[..., FastAPI]]:
    """A factory for apps that are started (lifespan run) inside the test's event loop."""
    stack: list[Any] = []

    async def build(
        handler: Handler = upstream_ok,
        *,
        catalog: Catalog | None = None,
        store: FakeKeyStore | None = None,
        routing: FakeRoutingStore | None = None,
        **settings: Any,
    ) -> FastAPI:
        chosen = catalog or make_catalog()
        app = create_app(
            Settings(**settings),
            catalog=chosen,
            key_store=store or key_store,
            routing_store=routing or default_routing_store(chosen),
            decision_writer=writer,
            upstream_transport=httpx2.MockTransport(handler),
        )
        context = app.router.lifespan_context(app)
        await context.__aenter__()
        stack.append((context, app))
        return app

    yield build  # type: ignore[misc]
    for context, _app in reversed(stack):
        await context.__aexit__(None, None, None)
