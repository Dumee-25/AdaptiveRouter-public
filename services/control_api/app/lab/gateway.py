"""The control plane's client for the gateway's Lab endpoints (ADR 0030).

``snapshot`` asks for a project's routing state as a stored-snapshot document;
``execute`` asks the gateway to make one live call along the aliases a stored
decision chose. Only the gateway holds the credential keys and the upstream
clients, so every model call Lab makes goes through it, governed like an
application's (admission, breakers, budgets, metering).

Whatever comes back is checked before it is used: codes must look like codes,
numbers like numbers. The completion text of an ``execute`` answer is returned to
the caller, which scores it or shows it once; nothing here stores or logs it.
"""

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from uuid import UUID

import httpx2

logger = logging.getLogger("tenax.control_api.lab.gateway")

SNAPSHOT_PATH = "/internal/v1/lab/snapshot"
EXECUTE_PATH = "/internal/v1/lab/execute"
# A live call is bounded by its policy's deadline (at most a few minutes); this covers it.
DEFAULT_TIMEOUT_SECONDS = 330.0

_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_ALIAS = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")
_TRACE_ID = re.compile(r"req_[0-9a-f]{32}")
_STATUSES = frozenset({"succeeded", "failed", "refused"})


class LabGatewayUnavailable(Exception):
    """The gateway could not be reached, refused the call, or answered unreadably."""


@dataclass(frozen=True, slots=True)
class SnapshotAnswer:
    found: bool
    snapshot: dict[str, Any] | None = None
    live_allowed: frozenset[UUID] = frozenset()


@dataclass(frozen=True, slots=True)
class ExecuteAnswer:
    status: str
    code: str | None = None
    reasons: dict[str, list[str]] = field(default_factory=dict)
    # The req_... id the call is recorded under: its trace in Insights.
    request_id: str | None = None
    served_alias: str | None = None
    served_deployment_id: UUID | None = None
    attempts: int = 0
    cost_usd: Decimal | None = None
    cost_uncertain: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    ttfb_ms: int | None = None
    duration_ms: int = 0
    content: str | None = None


class LabGateway(Protocol):
    def snapshot(
        self, *, org_id: UUID, project_id: UUID, task_classes: list[str]
    ) -> SnapshotAnswer: ...

    def execute(self, payload: Mapping[str, Any]) -> ExecuteAnswer: ...


class UnconfiguredLabGateway:
    """Used when GATEWAY_INTERNAL_URL or INTERNAL_API_TOKEN is not set."""

    def snapshot(
        self, *, org_id: UUID, project_id: UUID, task_classes: list[str]
    ) -> SnapshotAnswer:
        raise LabGatewayUnavailable("the gateway is not configured")

    def execute(self, payload: Mapping[str, Any]) -> ExecuteAnswer:
        raise LabGatewayUnavailable("the gateway is not configured")


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _trace_id(value: Any) -> str | None:
    return value if isinstance(value, str) and _TRACE_ID.fullmatch(value) else None


def _uuid(value: Any) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None


def _code(value: Any) -> str | None:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


def _decimal(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    return amount if amount.is_finite() and amount >= 0 else None


def parse_execute(body: Any) -> ExecuteAnswer:
    if not isinstance(body, dict) or body.get("status") not in _STATUSES:
        raise LabGatewayUnavailable("the gateway sent an answer that cannot be read")
    reasons: dict[str, list[str]] = {}
    raw_reasons = body.get("reasons")
    if isinstance(raw_reasons, dict):
        for alias, codes in raw_reasons.items():
            if isinstance(alias, str) and _ALIAS.fullmatch(alias) and isinstance(codes, list):
                reasons[alias] = [code for code in codes if _code(code)]
    served = body.get("served_alias")
    content = body.get("content")
    status = str(body["status"])
    return ExecuteAnswer(
        status=status,
        code=_code(body.get("code")) or (None if status == "succeeded" else "UPSTREAM_ERROR"),
        reasons=reasons,
        request_id=_trace_id(body.get("request_id")),
        served_alias=served if isinstance(served, str) and _ALIAS.fullmatch(served) else None,
        served_deployment_id=_uuid(body.get("served_deployment_id")),
        attempts=max(0, _int(body.get("attempts")) or 0),
        cost_usd=_decimal(body.get("cost_usd")),
        cost_uncertain=body.get("cost_uncertain") is True,
        input_tokens=_int(body.get("input_tokens")),
        output_tokens=_int(body.get("output_tokens")),
        ttfb_ms=_int(body.get("ttfb_ms")),
        duration_ms=max(0, _int(body.get("duration_ms")) or 0),
        content=content if isinstance(content, str) else None,
    )


class HttpLabGateway:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        client: httpx2.Client | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._token = token
        self._timeout = timeout_seconds
        self._owns_client = client is None
        # No redirects: a request carrying the token goes where it was sent, and nowhere else.
        self._client = client or httpx2.Client(follow_redirects=False)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _post(self, path: str, payload: Mapping[str, Any]) -> Any:
        try:
            response = self._client.post(
                self._base + path,
                json=dict(payload),
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=self._timeout,
            )
        except httpx2.HTTPError as exc:
            logger.warning("the gateway did not answer a Lab request (%s)", type(exc).__name__)
            raise LabGatewayUnavailable("the gateway did not answer") from exc
        if response.status_code != 200:
            logger.warning("the gateway refused a Lab request (%d)", response.status_code)
            raise LabGatewayUnavailable("the gateway refused the request")
        try:
            return response.json()
        except ValueError as exc:
            raise LabGatewayUnavailable("the gateway sent an answer that cannot be read") from exc

    def snapshot(
        self, *, org_id: UUID, project_id: UUID, task_classes: list[str]
    ) -> SnapshotAnswer:
        body = self._post(
            SNAPSHOT_PATH,
            {"org_id": str(org_id), "project_id": str(project_id), "task_classes": task_classes},
        )
        if not isinstance(body, dict) or not isinstance(body.get("found"), bool):
            raise LabGatewayUnavailable("the gateway sent an answer that cannot be read")
        if not body["found"]:
            return SnapshotAnswer(found=False)
        snapshot = body.get("snapshot")
        allowed = body.get("live_allowed_deployment_ids")
        if not isinstance(snapshot, dict) or not isinstance(allowed, list):
            raise LabGatewayUnavailable("the gateway sent an answer that cannot be read")
        ids = {_uuid(item) for item in allowed}
        return SnapshotAnswer(
            found=True,
            snapshot=snapshot,
            live_allowed=frozenset(item for item in ids if item is not None),
        )

    def execute(self, payload: Mapping[str, Any]) -> ExecuteAnswer:
        return parse_execute(self._post(EXECUTE_PATH, payload))
