"""Distributed admission state: key limits, deployment capacity, circuit breakers.

Run against Redis in memory (fakeredis, with real Lua), with a clock the test moves.
"""

import asyncio
import uuid

import fakeredis
import pytest

from app.coordination.state import (
    CircuitSettings,
    CoordinationUnavailable,
    DeploymentVerdict,
    KeyLimits,
    KeyVerdict,
    Outcome,
    RedisCoordinator,
)

pytestmark = pytest.mark.anyio

START = 1_800_000_000.0  # a minute boundary: 1_800_000_000 / 60 is whole


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def server() -> fakeredis.FakeServer:
    return fakeredis.FakeServer()


@pytest.fixture
def clock() -> Clock:
    return Clock()


def coordinator(
    server: fakeredis.FakeServer,
    clock: Clock,
    *,
    min_samples: int = 4,
    ratio: float = 0.5,
    cooldown: float = 30.0,
    probes: int = 1,
    lease_ttl: float = 200.0,
) -> RedisCoordinator:
    return RedisCoordinator(
        fakeredis.FakeAsyncRedis(server=server),
        circuit=CircuitSettings(
            window_seconds=60.0,
            min_samples=min_samples,
            failure_ratio=ratio,
            cooldown_seconds=cooldown,
            half_open_probes=probes,
        ),
        lease_ttl_seconds=lease_ttl,
        clock=clock,
    )


KEY = uuid.UUID(int=7)
DEPLOYMENT = uuid.UUID(int=8)


# --- keys -----------------------------------------------------------------------------


async def test_a_key_without_limits_touches_nothing(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock)

    admission = await coord.admit_key(KEY, KeyLimits(), tokens=10)

    assert admission.verdict is KeyVerdict.ALLOWED
    assert await fakeredis.FakeAsyncRedis(server=server).keys("*") == []


async def test_requests_per_minute_are_enforced_and_say_when_to_retry(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock)
    limits = KeyLimits(rpm=2)
    clock.advance(15)

    first = await coord.admit_key(KEY, limits, tokens=1)
    second = await coord.admit_key(KEY, limits, tokens=1)
    third = await coord.admit_key(KEY, limits, tokens=1)

    assert [first.verdict, second.verdict] == [KeyVerdict.ALLOWED, KeyVerdict.ALLOWED]
    assert third.verdict is KeyVerdict.RPM_EXCEEDED
    assert third.retry_after_seconds == 45  # until the window rolls over


async def test_the_previous_window_still_counts_while_it_overlaps(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock)
    limits = KeyLimits(rpm=2)
    clock.advance(50)
    await coord.admit_key(KEY, limits, tokens=1)
    await coord.admit_key(KEY, limits, tokens=1)

    clock.advance(15)  # 5 s into the next window: the last one still weighs 11/12
    soon = await coord.admit_key(KEY, limits, tokens=1)
    clock.advance(50)  # 55 s in: it weighs 1/12
    later = await coord.admit_key(KEY, limits, tokens=1)

    assert soon.verdict is KeyVerdict.RPM_EXCEEDED
    assert later.verdict is KeyVerdict.ALLOWED


async def test_tokens_per_minute_count_the_estimate_and_are_corrected(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock)
    limits = KeyLimits(tpm=1000)

    first = await coord.admit_key(KEY, limits, tokens=600)
    refused = await coord.admit_key(KEY, limits, tokens=600)
    # The first request used only 100 of the 600 it was counted for.
    await coord.adjust_key_tokens(KEY, 100 - 600)
    admitted = await coord.admit_key(KEY, limits, tokens=600)

    assert first.verdict is KeyVerdict.ALLOWED
    assert refused.verdict is KeyVerdict.TPM_EXCEEDED
    assert admitted.verdict is KeyVerdict.ALLOWED


async def test_a_refused_request_is_not_counted(server: fakeredis.FakeServer, clock: Clock) -> None:
    coord = coordinator(server, clock)
    limits = KeyLimits(rpm=10, tpm=100)

    await coord.admit_key(KEY, limits, tokens=90)
    for _ in range(5):
        assert (await coord.admit_key(KEY, limits, tokens=50)).verdict is KeyVerdict.TPM_EXCEEDED

    assert (await coord.admit_key(KEY, limits, tokens=10)).verdict is KeyVerdict.ALLOWED


async def test_concurrent_requests_hold_leases_that_are_released(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock)
    limits = KeyLimits(max_concurrent=2)

    a = await coord.admit_key(KEY, limits, tokens=1)
    b = await coord.admit_key(KEY, limits, tokens=1)
    full = await coord.admit_key(KEY, limits, tokens=1)
    assert a.lease_id is not None
    await coord.release_key(KEY, a.lease_id)
    after = await coord.admit_key(KEY, limits, tokens=1)

    assert (a.verdict, b.verdict) == (KeyVerdict.ALLOWED, KeyVerdict.ALLOWED)
    assert full.verdict is KeyVerdict.CONCURRENCY_EXCEEDED
    assert after.verdict is KeyVerdict.ALLOWED


async def test_an_abandoned_lease_expires(server: fakeredis.FakeServer, clock: Clock) -> None:
    coord = coordinator(server, clock, lease_ttl=10)
    limits = KeyLimits(max_concurrent=1)

    await coord.admit_key(KEY, limits, tokens=1)  # never released: its holder crashed
    blocked = await coord.admit_key(KEY, limits, tokens=1)
    clock.advance(11)
    freed = await coord.admit_key(KEY, limits, tokens=1)

    assert blocked.verdict is KeyVerdict.CONCURRENCY_EXCEEDED
    assert freed.verdict is KeyVerdict.ALLOWED


async def test_admission_is_atomic_under_concurrency(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock)
    limits = KeyLimits(rpm=5, max_concurrent=3)

    results = await asyncio.gather(*(coord.admit_key(KEY, limits, tokens=1) for _ in range(20)))

    allowed = [r for r in results if r.verdict is KeyVerdict.ALLOWED]
    assert len(allowed) == 3


async def test_keys_do_not_share_counters(server: fakeredis.FakeServer, clock: Clock) -> None:
    coord = coordinator(server, clock)
    limits = KeyLimits(rpm=1)

    await coord.admit_key(KEY, limits, tokens=1)
    other = await coord.admit_key(uuid.UUID(int=99), limits, tokens=1)

    assert other.verdict is KeyVerdict.ALLOWED


# --- deployments ----------------------------------------------------------------------


async def test_a_deployment_has_a_concurrency_ceiling(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock)

    first = await coord.admit_deployment(DEPLOYMENT, max_concurrency=1, rate_limit_rpm=None)
    second = await coord.admit_deployment(DEPLOYMENT, max_concurrency=1, rate_limit_rpm=None)
    await coord.finish_deployment(DEPLOYMENT, first, Outcome.SUCCESS)
    third = await coord.admit_deployment(DEPLOYMENT, max_concurrency=1, rate_limit_rpm=None)

    assert first.verdict is DeploymentVerdict.ALLOWED
    assert second.verdict is DeploymentVerdict.CONCURRENCY_FULL
    assert third.verdict is DeploymentVerdict.ALLOWED


async def test_a_deployment_rate_cap_is_enforced(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock)

    verdicts = []
    for _ in range(3):
        admission = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=2)
        verdicts.append(admission.verdict)
        await coord.finish_deployment(DEPLOYMENT, admission, Outcome.SUCCESS)

    assert verdicts == [
        DeploymentVerdict.ALLOWED,
        DeploymentVerdict.ALLOWED,
        DeploymentVerdict.RATE_CAP,
    ]


async def _run(coord: RedisCoordinator, outcome: Outcome) -> None:
    admission = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)
    assert admission.verdict is DeploymentVerdict.ALLOWED, admission
    await coord.finish_deployment(DEPLOYMENT, admission, outcome)


async def test_a_circuit_waits_for_enough_samples(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock, min_samples=4)

    for _ in range(3):
        await _run(coord, Outcome.FAILURE)

    assert await coord.open_circuits([DEPLOYMENT]) == frozenset()


async def test_a_circuit_opens_on_the_failure_ratio_and_refuses_during_cooldown(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock, min_samples=4, ratio=0.5, cooldown=30)

    for outcome in (Outcome.SUCCESS, Outcome.FAILURE, Outcome.SUCCESS, Outcome.FAILURE):
        await _run(coord, outcome)
    refused = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)

    assert await coord.open_circuits([DEPLOYMENT, uuid.UUID(int=55)]) == {DEPLOYMENT}
    assert refused.verdict is DeploymentVerdict.CIRCUIT_OPEN
    assert refused.retry_after_seconds == 30


async def test_neutral_outcomes_do_not_count(server: fakeredis.FakeServer, clock: Clock) -> None:
    # A 4xx, or a client that went away, says nothing about the deployment's health.
    coord = coordinator(server, clock, min_samples=2, ratio=0.5)

    for _ in range(10):
        await _run(coord, Outcome.NEUTRAL)
    await _run(coord, Outcome.FAILURE)

    assert await coord.open_circuits([DEPLOYMENT]) == frozenset()


async def test_failures_in_an_old_window_are_forgotten(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock, min_samples=4, ratio=0.5)

    for _ in range(3):
        await _run(coord, Outcome.FAILURE)
    clock.advance(61)
    await _run(coord, Outcome.FAILURE)

    assert await coord.open_circuits([DEPLOYMENT]) == frozenset()


async def _open(coord: RedisCoordinator) -> None:
    for _ in range(2):
        await _run(coord, Outcome.FAILURE)
    assert await coord.open_circuits([DEPLOYMENT]) == {DEPLOYMENT}


async def test_after_cooldown_one_probe_at_a_time_and_success_closes(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock, min_samples=2, cooldown=30, probes=1)
    await _open(coord)
    clock.advance(31)

    assert await coord.open_circuits([DEPLOYMENT]) == frozenset()  # half open
    probe = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)
    other = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)
    await coord.finish_deployment(DEPLOYMENT, probe, Outcome.SUCCESS)
    after = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)

    assert probe.verdict is DeploymentVerdict.ALLOWED
    assert probe.probe is True
    assert other.verdict is DeploymentVerdict.CIRCUIT_PROBING
    assert after.verdict is DeploymentVerdict.ALLOWED
    assert after.probe is False  # closed again


async def test_a_failed_probe_reopens_the_circuit(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock, min_samples=2, cooldown=30)
    await _open(coord)
    clock.advance(31)

    probe = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)
    await coord.finish_deployment(DEPLOYMENT, probe, Outcome.FAILURE)

    assert await coord.open_circuits([DEPLOYMENT]) == {DEPLOYMENT}
    refused = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)
    assert refused.verdict is DeploymentVerdict.CIRCUIT_OPEN


async def test_a_neutral_probe_lets_another_probe_through(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock, min_samples=2, cooldown=30)
    await _open(coord)
    clock.advance(31)

    probe = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)
    await coord.finish_deployment(DEPLOYMENT, probe, Outcome.NEUTRAL)
    retry = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)

    assert retry.verdict is DeploymentVerdict.ALLOWED
    assert retry.probe is True


async def test_an_abandoned_probe_frees_its_permit_after_the_lease_ttl(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock, min_samples=2, cooldown=30, lease_ttl=20)
    await _open(coord)
    clock.advance(31)

    await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)  # lost
    clock.advance(21)
    retry = await coord.admit_deployment(DEPLOYMENT, max_concurrency=10, rate_limit_rpm=None)

    assert retry.verdict is DeploymentVerdict.ALLOWED
    assert retry.probe is True


async def test_only_one_of_many_concurrent_requests_probes(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock, min_samples=2, cooldown=30, probes=1)
    await _open(coord)
    clock.advance(31)

    results = await asyncio.gather(
        *(
            coord.admit_deployment(DEPLOYMENT, max_concurrency=50, rate_limit_rpm=None)
            for _ in range(10)
        )
    )

    assert sum(1 for r in results if r.verdict is DeploymentVerdict.ALLOWED) == 1


# --- outages --------------------------------------------------------------------------


async def test_admission_fails_closed_when_redis_is_unreachable(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock)
    server.connected = False

    with pytest.raises(CoordinationUnavailable):
        await coord.admit_key(KEY, KeyLimits(rpm=10), tokens=1)
    with pytest.raises(CoordinationUnavailable):
        await coord.admit_deployment(DEPLOYMENT, max_concurrency=1, rate_limit_rpm=None)
    with pytest.raises(CoordinationUnavailable):
        await coord.open_circuits([DEPLOYMENT])
    assert await coord.ping() is False


async def test_releasing_never_raises_when_redis_is_unreachable(
    server: fakeredis.FakeServer, clock: Clock
) -> None:
    coord = coordinator(server, clock)
    admission = await coord.admit_deployment(DEPLOYMENT, max_concurrency=1, rate_limit_rpm=None)
    server.connected = False

    await coord.release_key(KEY, "lease")
    await coord.adjust_key_tokens(KEY, -5)
    await coord.finish_deployment(DEPLOYMENT, admission, Outcome.FAILURE)
