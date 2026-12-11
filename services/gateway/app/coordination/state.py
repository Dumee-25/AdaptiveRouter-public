"""Distributed admission state in Redis: key limits, deployment capacity, circuit breakers.

Every gateway instance shares these counters, so a limit holds across the fleet
(SPEC.md section 8.3: "avoid thundering herds with distributed coordination").
Redis is the live state only; configuration lives in PostgreSQL and is read per
request with the catalog and the key.

Failure policy (SPEC.md sections 8.4 and 12.3): when Redis cannot be reached,
admission **fails closed**. ``CoordinationUnavailable`` is raised and the request
is refused with a retryable 503; no request is let through unlimited. Releasing a
slot or recording an outcome after a call never fails the response: a lease that
is not released expires, and a lost outcome is one sample fewer.
"""

import logging
import math
import time
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.coordination import scripts

logger = logging.getLogger("tenax.gateway.coordination")

PREFIX = "tenax"
WINDOW_MS = 60_000  # rates are per minute
COUNTER_TTL_MS = 2 * WINDOW_MS


class CoordinationUnavailable(Exception):
    """Redis could not be used for an admission decision. The caller fails closed."""


class KeyVerdict(StrEnum):
    ALLOWED = "allowed"
    RPM_EXCEEDED = "rpm_exceeded"
    TPM_EXCEEDED = "tpm_exceeded"
    CONCURRENCY_EXCEEDED = "concurrency_exceeded"


class DeploymentVerdict(StrEnum):
    ALLOWED = "allowed"
    CIRCUIT_OPEN = "circuit_open"
    CIRCUIT_PROBING = "circuit_probing"  # half open, and its probe budget is in use
    CONCURRENCY_FULL = "concurrency_full"
    RATE_CAP = "rate_cap"


class Outcome(StrEnum):
    """What an upstream call says about its deployment's health."""

    NEUTRAL = "neutral"  # says nothing: a 4xx, a client that went away
    SUCCESS = "success"
    FAILURE = "failure"  # a transport failure, timeout, 5xx, 429 or broken stream


_KEY_CODES = {
    0: KeyVerdict.ALLOWED,
    1: KeyVerdict.RPM_EXCEEDED,
    2: KeyVerdict.TPM_EXCEEDED,
    3: KeyVerdict.CONCURRENCY_EXCEEDED,
}
_DEPLOYMENT_CODES = {
    0: DeploymentVerdict.ALLOWED,
    1: DeploymentVerdict.CIRCUIT_OPEN,
    2: DeploymentVerdict.CIRCUIT_PROBING,
    3: DeploymentVerdict.CONCURRENCY_FULL,
    4: DeploymentVerdict.RATE_CAP,
}
_OUTCOME_CODES = {Outcome.NEUTRAL: 0, Outcome.SUCCESS: 1, Outcome.FAILURE: 2}


@dataclass(frozen=True, slots=True)
class CircuitSettings:
    window_seconds: float
    min_samples: int
    failure_ratio: float
    cooldown_seconds: float
    half_open_probes: int


@dataclass(frozen=True, slots=True)
class KeyLimits:
    rpm: int | None = None
    tpm: int | None = None
    max_concurrent: int | None = None

    @property
    def any(self) -> bool:
        return self.rpm is not None or self.tpm is not None or self.max_concurrent is not None


@dataclass(frozen=True, slots=True)
class KeyAdmission:
    verdict: KeyVerdict
    retry_after_seconds: int = 0
    lease_id: str | None = None


@dataclass(frozen=True, slots=True)
class DeploymentAdmission:
    verdict: DeploymentVerdict
    lease_id: str | None = None
    probe: bool = False
    retry_after_seconds: int = 0


class Coordinator(Protocol):
    """What the request path needs from the shared state."""

    async def admit_key(self, key_id: UUID, limits: KeyLimits, *, tokens: int) -> KeyAdmission: ...

    async def adjust_key_tokens(self, key_id: UUID, delta: int) -> None: ...

    async def release_key(self, key_id: UUID, lease_id: str) -> None: ...

    async def open_circuits(self, deployment_ids: Iterable[UUID]) -> frozenset[UUID]: ...

    async def admit_deployment(
        self, deployment_id: UUID, *, max_concurrency: int, rate_limit_rpm: int | None
    ) -> DeploymentAdmission: ...

    async def finish_deployment(
        self, deployment_id: UUID, admission: DeploymentAdmission, outcome: Outcome
    ) -> None: ...

    async def ping(self) -> bool: ...


def _seconds(milliseconds: float) -> int:
    return max(1, math.ceil(milliseconds / 1000))


class RedisCoordinator:
    def __init__(
        self,
        client: Redis,
        *,
        circuit: CircuitSettings,
        lease_ttl_seconds: float,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._redis = client
        self._circuit = circuit
        self._lease_ttl_ms = int(lease_ttl_seconds * 1000)
        # Long enough to outlive any cooldown; refreshed on every write.
        self._circuit_ttl_ms = int(max(3600.0, circuit.cooldown_seconds * 4) * 1000)
        self._clock = clock
        self._admit_key = client.register_script(scripts.ADMIT_KEY)
        self._adjust_tokens = client.register_script(scripts.ADJUST_TOKENS)
        self._admit_deployment = client.register_script(scripts.ADMIT_DEPLOYMENT)
        self._finish_deployment = client.register_script(scripts.FINISH_DEPLOYMENT)

    def _now_ms(self) -> int:
        return int(self._clock() * 1000)

    # --- keys -------------------------------------------------------------------

    @staticmethod
    def _key_keys(key_id: UUID, now_ms: int) -> list[str]:
        # One hash tag per key, so the keys share a slot on a Redis Cluster.
        tag = f"{PREFIX}:{{key:{key_id}}}"
        index = now_ms // WINDOW_MS
        return [
            f"{tag}:rpm:{index}",
            f"{tag}:rpm:{index - 1}",
            f"{tag}:tpm:{index}",
            f"{tag}:tpm:{index - 1}",
            f"{tag}:concurrency",
        ]

    async def admit_key(self, key_id: UUID, limits: KeyLimits, *, tokens: int) -> KeyAdmission:
        if not limits.any:
            return KeyAdmission(KeyVerdict.ALLOWED)
        now = self._now_ms()
        lease = uuid.uuid4().hex if limits.max_concurrent is not None else None
        try:
            code, number = await self._admit_key(
                keys=self._key_keys(key_id, now),
                args=[
                    now,
                    WINDOW_MS,
                    limits.rpm or 0,
                    limits.tpm or 0,
                    max(0, tokens),
                    limits.max_concurrent or 0,
                    lease or "",
                    now + self._lease_ttl_ms,
                    COUNTER_TTL_MS,
                ],
            )
        except RedisError as exc:
            raise CoordinationUnavailable(type(exc).__name__) from exc
        verdict = _KEY_CODES[int(code)]
        if verdict is not KeyVerdict.ALLOWED:
            return KeyAdmission(verdict, retry_after_seconds=_seconds(int(number)))
        return KeyAdmission(verdict, lease_id=lease)

    async def adjust_key_tokens(self, key_id: UUID, delta: int) -> None:
        if delta == 0:
            return
        now = self._now_ms()
        try:
            await self._adjust_tokens(
                keys=[self._key_keys(key_id, now)[2]], args=[delta, COUNTER_TTL_MS]
            )
        except RedisError as exc:
            logger.warning("could not record a key's token usage (%s)", type(exc).__name__)

    async def release_key(self, key_id: UUID, lease_id: str) -> None:
        try:
            await self._redis.zrem(self._key_keys(key_id, 0)[4], lease_id)
        except RedisError as exc:  # the lease expires on its own
            logger.warning("could not release a key's slot (%s)", type(exc).__name__)

    # --- deployments ------------------------------------------------------------

    @staticmethod
    def _deployment_keys(deployment_id: UUID, now_ms: int) -> list[str]:
        tag = f"{PREFIX}:{{deployment:{deployment_id}}}"
        index = now_ms // WINDOW_MS
        return [
            f"{tag}:circuit",
            f"{tag}:concurrency",
            f"{tag}:rpm:{index}",
            f"{tag}:rpm:{index - 1}",
        ]

    async def open_circuits(self, deployment_ids: Iterable[UUID]) -> frozenset[UUID]:
        """The deployments whose circuit is open and still cooling down.

        A circuit whose cooldown has passed is half open: it is not reported here,
        and admission decides whether this request may be its probe.
        """
        ids: Sequence[UUID] = list(dict.fromkeys(deployment_ids))
        if not ids:
            return frozenset()
        now = self._now_ms()
        try:
            async with self._redis.pipeline(transaction=False) as pipe:
                for deployment_id in ids:
                    pipe.hmget(self._deployment_keys(deployment_id, now)[0], "state", "open_until")
                rows = await pipe.execute()
        except RedisError as exc:
            raise CoordinationUnavailable(type(exc).__name__) from exc
        open_ids: set[UUID] = set()
        for deployment_id, (state, open_until) in zip(ids, rows, strict=True):
            if _text(state) == "open" and int(float(_text(open_until) or 0)) > now:
                open_ids.add(deployment_id)
        return frozenset(open_ids)

    async def admit_deployment(
        self, deployment_id: UUID, *, max_concurrency: int, rate_limit_rpm: int | None
    ) -> DeploymentAdmission:
        now = self._now_ms()
        lease = uuid.uuid4().hex
        try:
            code, number = await self._admit_deployment(
                keys=self._deployment_keys(deployment_id, now),
                args=[
                    now,
                    max_concurrency,
                    lease,
                    now + self._lease_ttl_ms,
                    rate_limit_rpm or 0,
                    WINDOW_MS,
                    self._circuit.half_open_probes,
                    self._circuit_ttl_ms,
                    self._lease_ttl_ms,
                ],
            )
        except RedisError as exc:
            raise CoordinationUnavailable(type(exc).__name__) from exc
        verdict = _DEPLOYMENT_CODES[int(code)]
        if verdict is not DeploymentVerdict.ALLOWED:
            return DeploymentAdmission(verdict, retry_after_seconds=_seconds(int(number)))
        return DeploymentAdmission(verdict, lease_id=lease, probe=int(number) == 1)

    async def finish_deployment(
        self, deployment_id: UUID, admission: DeploymentAdmission, outcome: Outcome
    ) -> None:
        if admission.lease_id is None:
            return
        now = self._now_ms()
        circuit = self._circuit
        try:
            code, _ = await self._finish_deployment(
                keys=self._deployment_keys(deployment_id, now)[:2],
                args=[
                    now,
                    admission.lease_id,
                    _OUTCOME_CODES[outcome],
                    1 if admission.probe else 0,
                    int(circuit.window_seconds * 1000),
                    circuit.min_samples,
                    circuit.failure_ratio,
                    int(circuit.cooldown_seconds * 1000),
                    self._circuit_ttl_ms,
                ],
            )
        except RedisError as exc:
            logger.warning("could not record a deployment outcome (%s)", type(exc).__name__)
            return
        if int(code) == 1:
            logger.warning("circuit opened for deployment %s", deployment_id)
        elif int(code) == 2:
            logger.info("circuit closed for deployment %s", deployment_id)

    async def ping(self) -> bool:
        try:
            return bool(await self._redis.ping())
        except RedisError:
            return False


def _text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode()
    return str(value)
