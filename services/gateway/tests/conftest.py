"""Shared fixtures: a fake key store, an in-code catalog, a ledger in memory, Redis in
memory, and ways to drive the app."""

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
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from typing import Any, NoReturn

import fakeredis
import httpx2
import pytest
from adaptive_router import (
    Candidate,
    CapabilityProfile,
    EvaluationSetInfo,
    LatencyPrior,
    PolicyDocument,
    RateCard,
    document_hash,
    parse_policy,
)
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tenax_security.vault import (
    CredentialOpener,
    CredentialSealer,
    opener_from_config,
    sealer_from_config,
)
from tenax_security.virtual_keys import hash_key

from app.auth.store import KeyRecord
from app.catalog import Catalog
from app.main import create_app
from app.metering.ledger import (
    AttemptRecord,
    LastAttempt,
    RequestEnd,
    RequestStart,
    Reservation,
    ReservationStatus,
)
from app.providers.base import Capabilities, Deployment
from app.routing.accounts import AccountRecord, AccountStore
from app.routing.decision_record import ServedDecision
from app.routing.live_shadow import LiveShadowItem, LiveShadowRecord
from app.routing.recorder import (
    KeyUsage,
    OutputObservation,
    ShadowDecisionRecord,
)
from app.routing.snapshot import (
    LabState,
    LiveShadowApproval,
    LoadedCanary,
    LoadedPolicy,
    OutputStatsRecord,
    PolicyRef,
    QualityRecord,
    RoutingSnapshot,
    TaskEvidence,
)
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
DEV_ENCRYPTION_KEY = "gateway-test-placeholder"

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


_IDS = uuid.UUID(int=0xDEC1DE)


def deployment_id_for(alias: str) -> uuid.UUID:
    """A stable id per test alias, so evidence recorded for it can be addressed."""
    return uuid.uuid5(_IDS, f"deployment/{alias}")


def account_id_for(alias: str) -> uuid.UUID:
    return uuid.uuid5(_IDS, f"account/{alias}")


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
        deployment_id=deployment_id_for(alias),
        org_id=ORG_ID,
        provider_account_id=account_id_for(alias),
    )
    return replace(base, **overrides)


@pytest.fixture(scope="session")
def sealer() -> CredentialSealer:
    return sealer_from_config(
        public_keys_json=None,
        active_key_id=None,
        dev_secret=DEV_ENCRYPTION_KEY,
        allow_dev_key=True,
    )


@pytest.fixture(scope="session")
def opener() -> CredentialOpener:
    return opener_from_config(
        private_keys_json=None, dev_secret=DEV_ENCRYPTION_KEY, allow_dev_key=True
    )


def sealed_for(sealer: CredentialSealer, deployment: Deployment, secret: str) -> bytes:
    """What the control API would have stored for this deployment's account."""
    from tenax_security.vault import credential_context

    assert deployment.org_id is not None
    assert deployment.provider_account_id is not None
    return sealer.seal(
        secret, context=credential_context(deployment.org_id, deployment.provider_account_id)
    )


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
        catalog: Catalog | None = None,
        named: Mapping[str, PolicyDocument] | None = None,
        shadow: PolicyDocument | None = None,
        evaluation_sets: Mapping[str, EvaluationSetInfo] | None = None,
        quality_results: Collection[QualityRecord] = (),
        output_stats: OutputStatsRecord | None = None,
        budget_remaining_usd: Decimal | None = None,
        budgeted: bool = True,
        canary: tuple[uuid.UUID, int, PolicyDocument] | None = None,
        live_shadow: LiveShadowApproval | None = None,
    ) -> None:
        self.live_shadow = live_shadow
        self.default = default
        # (id, percent, the candidate, which is version 2 of its policy)
        self.canary = canary
        self.budget_remaining_usd = budget_remaining_usd
        self.budgeted = budgeted
        self.catalog_value = catalog if catalog is not None else Catalog()
        self.named = dict(named or {})
        self.shadow = shadow
        self.evaluation_sets = dict(evaluation_sets or {})
        self.quality_results = tuple(quality_results)
        self.output_stats = output_stats or OutputStatsRecord()
        self.fail = False
        self.healthy = True
        self.requests: list[tuple[uuid.UUID, str | None, str]] = []

    async def catalog(self, project_id: uuid.UUID) -> Catalog:
        if self.fail:
            raise ConnectionError("database is down")
        return self.catalog_value

    async def snapshot(
        self, project_id: uuid.UUID, *, policy_name: str | None, task_class: str
    ) -> RoutingSnapshot:
        self.requests.append((project_id, policy_name, task_class))
        if self.fail:
            raise ConnectionError("database is down")
        document = self.named.get(policy_name) if policy_name else self.default
        sets = {n: s for n, s in self.evaluation_sets.items() if s.task_class == task_class}
        return RoutingSnapshot(
            catalog=self.catalog_value,
            served=None if document is None else loaded(document),
            shadow=None if self.shadow is None else loaded(self.shadow),
            evaluation_sets=sets,
            quality_results=tuple(r for r in self.quality_results if r.evaluation_set in sets),
            output_stats=self.output_stats,
            budget_remaining_usd=self.budget_remaining_usd,
            budgeted=self.budgeted,
            canary=None
            if self.canary is None
            else LoadedCanary(self.canary[0], self.canary[1], loaded(self.canary[2], version=2)),
            live_shadow=self.live_shadow,
        )

    async def lab_state(
        self, org_id: uuid.UUID, project_id: uuid.UUID, task_classes: Sequence[str]
    ) -> LabState | None:
        if self.fail:
            raise ConnectionError("database is down")
        if org_id != ORG_ID or project_id != PROJECT_ID:
            return None
        evidence: dict[str, TaskEvidence] = {}
        for task_class in task_classes:
            sets = {n: s for n, s in self.evaluation_sets.items() if s.task_class == task_class}
            evidence[task_class] = TaskEvidence(
                evaluation_sets=sets,
                quality_results=tuple(r for r in self.quality_results if r.evaluation_set in sets),
                output_stats=self.output_stats,
            )
        return LabState(self.catalog_value, evidence, self.budget_remaining_usd, self.budgeted)

    async def ping(self) -> bool:
        return self.healthy


class FakeAccountStore:
    """Provider accounts by (organization, account) id, as the database would hold them."""

    def __init__(self, *accounts: AccountRecord) -> None:
        self._accounts = {(a.org_id, a.provider_account_id): a for a in accounts}

    async def find_account(self, org_id: uuid.UUID, provider_account_id: uuid.UUID) -> Any:
        return self._accounts.get((org_id, provider_account_id))


class RecordingWriter:
    """Collects what the recorder would have written (the off-path telemetry)."""

    def __init__(self) -> None:
        self.shadow: list[ShadowDecisionRecord] = []
        self.observations: list[OutputObservation] = []
        self.key_usage: list[KeyUsage] = []
        self.fail = False

    async def write_shadow(self, record: ShadowDecisionRecord) -> None:
        if self.fail:
            raise ConnectionError("database is down")
        self.shadow.append(record)

    async def observe_output(self, observation: OutputObservation) -> None:
        if self.fail:
            raise ConnectionError("database is down")
        self.observations.append(observation)

    async def touch_key(self, usage: KeyUsage) -> None:
        if self.fail:
            raise ConnectionError("database is down")
        self.key_usage.append(usage)


async def stalled_query() -> NoReturn:
    """A query on a database that has stopped answering: no result, and when cancelled it
    ends at once, as the gateway's connections make it (ADR 0044)."""
    await asyncio.sleep(3600)
    raise AssertionError("unreachable")


@dataclass
class LedgerRequest:
    start: RequestStart
    end: RequestEnd | None = None
    attempts: list[AttemptRecord] = field(default_factory=list)


class RecordingLedger:
    """The durable ledger, in memory.

    ``budget_usd`` is one hard budget for the project (None: no budget). A
    reservation is checked and taken without awaiting in between, so it is as
    atomic here as the database's conditional update is.
    """

    def __init__(self, *, budget_usd: Decimal | None = None) -> None:
        self.requests: dict[uuid.UUID, LedgerRequest] = {}
        # Routing decisions, written with their request (ADR 0034).
        self.decisions: list[ServedDecision] = []
        self.budget_usd = budget_usd
        self.spent = Decimal(0)
        self.reserved = Decimal(0)
        self.holds: dict[uuid.UUID, Decimal] = {}
        self.settled: dict[uuid.UUID, Decimal] = {}
        self.fail_begin = False
        self.fail_reserve = False
        self.fail_record = False

    async def begin(self, request: RequestStart, decision: ServedDecision | None = None) -> None:
        if self.fail_begin:
            raise ConnectionError("database is down")
        self.requests[request.id] = LedgerRequest(start=request)
        if decision is not None:
            self.decisions.append(decision)

    async def reserve(
        self, request: RequestStart, *, ordinal: int, amount_usd: Decimal, expires_at: datetime
    ) -> Reservation:
        if self.fail_reserve:
            raise ConnectionError("database is down")
        if self.budget_usd is None:
            return Reservation(ReservationStatus.NOT_NEEDED)
        if self.spent + self.reserved + amount_usd > self.budget_usd:
            return Reservation(ReservationStatus.DENIED)
        reservation_id = uuid.uuid4()
        self.reserved += amount_usd
        self.holds[reservation_id] = amount_usd
        return Reservation(ReservationStatus.RESERVED, id=reservation_id, amount_usd=amount_usd)

    def _settle(self, reservation: Reservation | None, amount: Decimal) -> None:
        if reservation is None or reservation.id is None:
            return
        held = self.holds.pop(reservation.id, None)
        if held is None:
            return
        self.reserved -= held
        self.spent += amount
        self.settled[reservation.id] = amount

    async def record_attempt(self, attempt: AttemptRecord, reservation: Reservation | None) -> None:
        if self.fail_record:
            raise ConnectionError("database is down")
        self.requests[attempt.request.id].attempts.append(attempt)
        self._settle(reservation, attempt.cost.amount_usd if attempt.cost else Decimal(0))

    async def release(self, reservation: Reservation) -> None:
        self._settle(reservation, Decimal(0))

    async def finish(
        self, request: RequestStart, end: RequestEnd, last: LastAttempt | None = None
    ) -> None:
        if last is not None:
            await RecordingLedger.record_attempt(self, last.record, last.reservation)
        self.requests[request.id].end = end

    async def expire_reservations(self, now: datetime) -> int:
        return 0

    @property
    def only(self) -> LedgerRequest:
        """The one request recorded (tests that make one request)."""
        assert len(self.requests) == 1, list(self.requests.values())
        return next(iter(self.requests.values()))


class RecordingLiveShadowStore:
    """The live shadow day counter and results, in memory."""

    def __init__(self) -> None:
        self.spent = Decimal(0)
        self.calls = 0
        self.charges: list[Decimal] = []
        self.records: list[LiveShadowRecord] = []

    async def charge(self, item: LiveShadowItem, *, day: date, amount_usd: Decimal) -> bool:
        if self.spent + amount_usd > item.approval.daily_limit_usd:
            return False
        self.spent += amount_usd
        self.calls += 1
        self.charges.append(amount_usd)
        return True

    async def settle(
        self, item: LiveShadowItem, *, day: date, charged_usd: Decimal, cost_usd: Decimal | None
    ) -> None:
        self.spent += (cost_usd or Decimal(0)) - charged_usd
        self.calls -= cost_usd is None

    async def record(self, record: LiveShadowRecord) -> None:
        self.records.append(record)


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


@pytest.fixture
def ledger() -> RecordingLedger:
    return RecordingLedger()


@pytest.fixture
def live_shadow_store() -> RecordingLiveShadowStore:
    return RecordingLiveShadowStore()


@pytest.fixture
def redis_server() -> fakeredis.FakeServer:
    """Redis in memory, one per test. ``connected = False`` simulates an outage."""
    return fakeredis.FakeServer()


def fake_redis(server: fakeredis.FakeServer) -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis(server=server)


def _routing_for(catalog: Catalog | None, routing: FakeRoutingStore | None) -> FakeRoutingStore:
    """The routing state for a test: the given store, carrying the given catalog."""
    if routing is None:
        return default_routing_store(catalog or make_catalog())
    if catalog is not None:
        routing.catalog_value = catalog
    elif not routing.catalog_value.deployments:
        routing.catalog_value = make_catalog()
    return routing


def default_routing_store(catalog: Catalog) -> FakeRoutingStore:
    """A policy that routes to the catalog's first deployment, as before routing existed."""
    return FakeRoutingStore(
        policy_document([d.alias for d in catalog.deployments]), catalog=catalog
    )


@pytest.fixture
def gateway(
    key_store: FakeKeyStore,
    writer: RecordingWriter,
    opener: CredentialOpener,
    ledger: RecordingLedger,
    live_shadow_store: RecordingLiveShadowStore,
    redis_server: fakeredis.FakeServer,
) -> Iterator[GatewayFactory]:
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
        accounts: AccountStore | None = None,
        metering: Any = None,
        **settings: Any,
    ) -> TestClient:
        routing_store = _routing_for(catalog, routing)
        app = create_app(
            Settings(**{"retry_backoff_seconds": 0, **settings}),
            key_store=store or key_store,
            routing_store=routing_store,
            decision_writer=writer,
            account_store=accounts,
            opener=opener,
            upstream_transport=httpx2.MockTransport(handler),
            redis_client=fake_redis(redis_server),
            ledger=metering if metering is not None else ledger,
            live_shadow_store=live_shadow_store,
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
    key_store: FakeKeyStore,
    writer: RecordingWriter,
    opener: CredentialOpener,
    ledger: RecordingLedger,
    live_shadow_store: RecordingLiveShadowStore,
    redis_server: fakeredis.FakeServer,
) -> AsyncIterator[Callable[..., FastAPI]]:
    """A factory for apps that are started (lifespan run) inside the test's event loop."""
    stack: list[Any] = []

    async def build(
        handler: Handler = upstream_ok,
        *,
        catalog: Catalog | None = None,
        store: FakeKeyStore | None = None,
        routing: FakeRoutingStore | None = None,
        metering: Any = None,
        **settings: Any,
    ) -> FastAPI:
        app = create_app(
            Settings(**{"retry_backoff_seconds": 0, **settings}),
            key_store=store or key_store,
            routing_store=_routing_for(catalog, routing),
            decision_writer=writer,
            opener=opener,
            upstream_transport=httpx2.MockTransport(handler),
            redis_client=fake_redis(redis_server),
            ledger=metering if metering is not None else ledger,
            live_shadow_store=live_shadow_store,
        )
        context = app.router.lifespan_context(app)
        await context.__aenter__()
        stack.append((context, app))
        return app

    yield build  # type: ignore[misc]
    for context, _app in reversed(stack):
        await context.__aexit__(None, None, None)
