"""Load and failure tests for the gateway (SPEC.md 16.3, 18; docs/operations/load-tests.md).

    uv run scripts/tasks.py up
    uv run scripts/tasks.py load                      # steady load, then streaming
    uv run scripts/tasks.py load --failures           # ...and the failure phases
    uv run scripts/tasks.py load --duration 60 --concurrency 32 --out load.json

Against the development stack and its bundled mock upstream: nothing billable is called.
Two kinds of load:

- **paced** (open loop): requests arrive at a fixed average rate with random (Poisson)
  spacing, whether or not earlier ones have finished, as independent users would send
  them. SPEC.md 16.3's overhead hypothesis is about "representative local load", so it is
  checked here, at the rate the pilot envelope supports (`--rate`, default 20 a second),
  for at least a minute and after a short rest: a shorter phase straight after the
  saturating warm-up can pass or fail by chance (docs/operations/load-tests.md).
- **saturating** (closed loop): each client thread keeps one HTTP connection open and
  sends requests back to back. This finds the process's capacity; past it, requests wait
  their turn inside the process, so its overhead is reported but is not the hypothesis.

The report has two views of latency:

- **end to end**, measured by the clients: what an application sees, including the mock
  upstream (which answers at once) and the loopback network;
- **the gateway's own**, from its Prometheus histograms on the private listener, read
  before and after each phase: routing (the engine's evaluation) and overhead (arrival to
  first byte, minus the upstream's time to first byte). These are what SPEC.md 16.3's
  hypotheses are about (routing p95 <= 25 ms, overhead p95 <= 75 ms). A histogram gives a
  percentile as the upper bound of the bucket it falls in, so "<= 25 ms" is exact and
  "<= 10 ms" means "somewhere between 5 and 10".

Failure phases, each under the same steady load:

- a failing upstream: part of the traffic names a deployment that always answers 503; it
  must be refused quickly and retryably, its circuit must open, and the healthy traffic
  beside it must keep being served;
- Redis outage: the gateway must refuse governed traffic (retryable 503) rather than serve
  it without rate limits, and recover when Redis returns;
- database pause: requests that cannot be recorded must be refused (retryable 503), never
  served unrecorded; no request, served or refused, may wait out more than one database
  timeout (ADR 0044); and the gateway must recover.

Standard library only. Exit status is non-zero if a phase fails its checks.
"""

from __future__ import annotations

import http.client
import json
import os
import platform
import queue
import random
import re
import shutil
import subprocess
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
HOST, PORT = "127.0.0.1", 18080
DEV_KEY = "tx_test_dev_only_key_for_local_use_0000000000000000000"
MESSAGES = [{"role": "user", "content": "Say hello."}]
# Enough client threads that a paced phase never waits on its own clients.
PACED_CLIENTS = 32
# The paced phase is at least this long, whatever --duration says. Its check allows one
# request in twenty past 75 ms, and those come in bursts: 20 s at 12 a second is about 240
# requests, few enough for two or three bursts to decide the answer.
PACED_SECONDS = 60.0
# How long the gateway rests between the saturating warm-up and the paced phase.
REST_SECONDS = 10.0
OVERHEAD_TARGET_SECONDS = 0.075
# The most a request may take while the database is paused: the gateway's routing-state
# timeout (ROUTING_STATE_TIMEOUT_SECONDS, 2 s by default), which a request waits out at
# most once (ADR 0044), and 1 s for the rest of its work under load.
STALL_BOUND_MS = 3000
METRICS_PROBE = (
    "import urllib.request;"
    "print(urllib.request.urlopen('http://127.0.0.1:9090/metrics', timeout=5).read().decode())"
)
LABEL = re.compile(r'([a-z_]+)="([^"]*)"')
SAMPLE = re.compile(r"^(?P<name>[a-z_]+)(?:\{(?P<labels>[^}]*)\})? (?P<value>[-+0-9.eE]+|NaN)$")


def _docker() -> str:
    path = shutil.which("docker")
    if path is None:
        raise SystemExit("error: 'docker' not found on PATH. Install and start Docker Desktop.")
    return path


def compose(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [_docker(), "compose", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )


# --- metrics ---------------------------------------------------------------------------------


def scrape() -> dict[tuple[str, frozenset[tuple[str, str]]], float]:
    """The gateway's metrics, read on its private listener from inside the container."""
    result = compose("exec", "-T", "gateway", "python", "-c", METRICS_PROBE)
    if result.returncode != 0:
        raise SystemExit(f"cannot read the gateway's metrics: {result.stderr.strip()[-300:]}")
    samples: dict[tuple[str, frozenset[tuple[str, str]]], float] = {}
    for line in result.stdout.splitlines():
        match = SAMPLE.match(line.strip())
        if not match:
            continue
        labels = frozenset(LABEL.findall(match["labels"] or ""))
        samples[(match["name"], labels)] = float(match["value"])
    return samples


def histogram_quantile(
    before: dict[tuple[str, frozenset[tuple[str, str]]], float],
    after: dict[tuple[str, frozenset[tuple[str, str]]], float],
    name: str,
    q: float,
    where: dict[str, str] | None = None,
) -> tuple[float | None, int]:
    """(upper bound in seconds of the bucket holding quantile q, observations) for a phase."""
    buckets: dict[float, float] = {}
    for (metric, labels), value in after.items():
        if metric != f"{name}_bucket":
            continue
        tags = dict(labels)
        if where and any(tags.get(k) != v for k, v in where.items()):
            continue
        bound = float("inf") if tags["le"] == "+Inf" else float(tags["le"])
        buckets[bound] = buckets.get(bound, 0.0) + value - before.get((metric, labels), 0.0)
    if not buckets:
        return None, 0
    ordered = sorted(buckets.items())
    total = ordered[-1][1]
    if total <= 0:
        return None, 0
    for bound, cumulative in ordered:
        if cumulative >= q * total:
            return bound, int(total)
    return float("inf"), int(total)


def share_within(
    before: dict[tuple[str, frozenset[tuple[str, str]]], float],
    after: dict[tuple[str, frozenset[tuple[str, str]]], float],
    name: str,
    bound: float,
) -> float | None:
    """The percentage of a phase's observations at or under one of the bucket bounds."""
    within = total = 0.0
    for (metric, labels), value in after.items():
        delta = value - before.get((metric, labels), 0.0)
        if metric == f"{name}_bucket" and dict(labels)["le"] == str(bound):
            within += delta
        elif metric == f"{name}_count":
            total += delta
    return round(100 * within / total, 1) if total else None


def counter_delta(
    before: dict[tuple[str, frozenset[tuple[str, str]]], float],
    after: dict[tuple[str, frozenset[tuple[str, str]]], float],
    name: str,
) -> dict[str, float]:
    out: dict[str, float] = {}
    for (metric, labels), value in after.items():
        if metric == name:
            delta = value - before.get((metric, labels), 0.0)
            if delta:
                out[",".join(f"{k}={v}" for k, v in sorted(labels))] = delta
    return out


# --- load ------------------------------------------------------------------------------------


@dataclass
class Tally:
    latencies: list[float] = field(default_factory=list)
    statuses: Counter[int] = field(default_factory=Counter)
    retryable_refusals: int = 0
    errors: Counter[str] = field(default_factory=Counter)
    # The slowest answer of any status, refusals included.
    slowest: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, status: int, seconds: float, body: bytes) -> None:
        with self.lock:
            self.statuses[status] += 1
            self.slowest = max(self.slowest, seconds)
            if status == 200:
                self.latencies.append(seconds)
            elif status in (429, 502, 503, 504):
                try:
                    if json.loads(body)["error"]["retryable"] is True:
                        self.retryable_refusals += 1
                except (ValueError, KeyError, TypeError):
                    pass


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(q * len(ordered)) - 1))
    return ordered[index]


def _client(
    stop: threading.Event,
    tally: Tally,
    choose_model: Callable[[int], str],
    stream: bool,
    worker: int,
) -> None:
    connection = http.client.HTTPConnection(HOST, PORT, timeout=30)
    sent = 0
    while not stop.is_set():
        body = json.dumps(
            {"model": choose_model(worker * 100_000 + sent), "messages": MESSAGES, "stream": stream}
        )
        started = time.perf_counter()
        try:
            connection.request(
                "POST",
                "/v1/chat/completions",
                body=body,
                headers={"Authorization": f"Bearer {DEV_KEY}", "Content-Type": "application/json"},
            )
            response = connection.getresponse()
            data = response.read()
            tally.add(response.status, time.perf_counter() - started, data)
        except (OSError, http.client.HTTPException) as exc:
            with tally.lock:
                tally.errors[type(exc).__name__] += 1
            connection.close()
            connection = http.client.HTTPConnection(HOST, PORT, timeout=30)
            time.sleep(0.05)
        sent += 1
    connection.close()


def drive(
    seconds: float,
    concurrency: int,
    *,
    stream: bool = False,
    choose_model: Callable[[int], str] = lambda _: "tenax/auto",
    during: Callable[[], None] | None = None,
) -> tuple[Tally, float]:
    tally, stop = Tally(), threading.Event()
    threads = [
        threading.Thread(target=_client, args=(stop, tally, choose_model, stream, n), daemon=True)
        for n in range(concurrency)
    ]
    started = time.perf_counter()
    for thread in threads:
        thread.start()
    if during is not None:
        during()
    remaining = seconds - (time.perf_counter() - started)
    if remaining > 0:
        time.sleep(remaining)
    stop.set()
    for thread in threads:
        thread.join(timeout=35)
    return tally, time.perf_counter() - started


def drive_paced(seconds: float, rate: float, *, seed: int = 7) -> tuple[Tally, float]:
    """Open-loop load: Poisson arrivals at `rate` a second, for `seconds`."""
    chooser = random.Random(seed)  # noqa: S311 - a reproducible schedule, not a secret
    arrivals: queue.SimpleQueue[float | None] = queue.SimpleQueue()
    at = 0.0
    while True:
        at += chooser.expovariate(rate)
        if at >= seconds:
            break
        arrivals.put(at)
    for _ in range(PACED_CLIENTS):
        arrivals.put(None)
    tally = Tally()
    started = time.perf_counter()

    def client() -> None:
        connection = http.client.HTTPConnection(HOST, PORT, timeout=30)
        while (at := arrivals.get()) is not None:
            delay = started + at - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            sent = time.perf_counter()
            try:
                connection.request(
                    "POST",
                    "/v1/chat/completions",
                    body=json.dumps({"model": "tenax/auto", "messages": MESSAGES}),
                    headers={
                        "Authorization": f"Bearer {DEV_KEY}",
                        "Content-Type": "application/json",
                    },
                )
                response = connection.getresponse()
                tally.add(response.status, time.perf_counter() - sent, response.read())
            except (OSError, http.client.HTTPException) as exc:
                with tally.lock:
                    tally.errors[type(exc).__name__] += 1
                connection.close()
                connection = http.client.HTTPConnection(HOST, PORT, timeout=30)
        connection.close()

    threads = [threading.Thread(target=client, daemon=True) for _ in range(PACED_CLIENTS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=seconds + 35)
    return tally, time.perf_counter() - started


def _ms(value: float | None) -> float | None:
    return None if value is None else round(value * 1000, 1)


def summarize(name: str, tally: Tally, elapsed: float, before: Any, after: Any) -> dict[str, Any]:
    total = sum(tally.statuses.values())
    routing_p95, routed = histogram_quantile(before, after, "tenax_gateway_routing_seconds", 0.95)
    overhead_p50, _ = histogram_quantile(before, after, "tenax_gateway_overhead_seconds", 0.50)
    overhead_p95, measured = histogram_quantile(
        before, after, "tenax_gateway_overhead_seconds", 0.95
    )
    return {
        "phase": name,
        "seconds": round(elapsed, 1),
        "requests": total,
        "throughput_rps": round(total / elapsed, 1) if elapsed else None,
        "statuses": dict(sorted(tally.statuses.items())),
        "retryable_refusals": tally.retryable_refusals,
        "client_errors": dict(tally.errors),
        "end_to_end_ms": {
            "p50": _ms(percentile(tally.latencies, 0.50)),
            "p95": _ms(percentile(tally.latencies, 0.95)),
            "p99": _ms(percentile(tally.latencies, 0.99)),
        },
        "slowest_ms": _ms(tally.slowest) if total else None,
        "gateway_routing_p95_le_ms": _ms(routing_p95),
        "gateway_routing_observations": routed,
        "gateway_overhead_le_ms": {"p50": _ms(overhead_p50), "p95": _ms(overhead_p95)},
        "gateway_overhead_within_75_ms_percent": share_within(
            before, after, "tenax_gateway_overhead_seconds", OVERHEAD_TARGET_SECONDS
        ),
        "gateway_overhead_observations": measured,
        "dropped_telemetry": counter_delta(before, after, "tenax_telemetry_events_dropped_total"),
    }


# --- phases ----------------------------------------------------------------------------------


def wait_ready(seconds: float = 60) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            connection = http.client.HTTPConnection(HOST, PORT, timeout=3)
            connection.request("GET", "/health/ready")
            if connection.getresponse().status == 200:
                return True
        except (OSError, http.client.HTTPException):
            pass
        time.sleep(1)
    return False


def served_once() -> int:
    connection = http.client.HTTPConnection(HOST, PORT, timeout=30)
    connection.request(
        "POST",
        "/v1/chat/completions",
        body=json.dumps({"model": "tenax/auto", "messages": MESSAGES}),
        headers={"Authorization": f"Bearer {DEV_KEY}", "Content-Type": "application/json"},
    )
    return connection.getresponse().status


def run(*, duration: float, concurrency: int, rate: float, failures: bool, out: str | None) -> bool:
    if not wait_ready(10):
        print("the gateway is not ready on 127.0.0.1:18080: run `tasks.py up` first")
        return False
    if served_once() != 200:
        print("a single request is not served: check the seeded project's policy first")
        return False
    report: dict[str, Any] = {
        "environment": {
            "machine": platform.platform(),
            "processor": platform.processor() or platform.machine(),
            "cpus": os.cpu_count(),
            "python": platform.python_version(),
            "stack": "docker compose (development), mock upstream, one gateway process",
            "concurrency": concurrency,
            "paced_rate_per_second": rate,
            "duration_seconds": duration,
            "paced_duration_seconds": max(duration, PACED_SECONDS),
        },
        "phases": [],
    }
    checks: list[tuple[str, bool]] = []

    def phase(name: str, *, paced: bool = False, **kwargs: Any) -> dict[str, Any]:
        before = scrape()
        if paced:
            tally, elapsed = drive_paced(max(duration, PACED_SECONDS), rate)
        else:
            tally, elapsed = drive(duration, concurrency, **kwargs)
        after = scrape()
        summary = summarize(name, tally, elapsed, before, after)
        report["phases"].append(summary)
        print(json.dumps(summary), flush=True)
        return {"summary": summary, "tally": tally, "before": before, "after": after}

    phase("warm-up")
    time.sleep(REST_SECONDS)
    paced = phase(f"paced, {rate:g} a second", paced=True)["summary"]
    checks.append(("paced: no failed request", set(paced["statuses"]) == {200}))
    checks.append(("paced: no client error", not paced["client_errors"]))
    routing = paced["gateway_routing_p95_le_ms"]
    overhead = paced["gateway_overhead_le_ms"]["p95"]
    checks.append(("paced: routing p95 <= 25 ms", routing is not None and routing <= 25))
    share = paced["gateway_overhead_within_75_ms_percent"]
    checks.append(
        (
            f"paced: overhead p95 <= 75 ms ({share}% of requests within it)",
            overhead is not None and overhead <= 75,
        )
    )
    steady = phase("saturating, non-streaming")["summary"]
    checks.append(("saturating: no failed request", set(steady["statuses"]) == {200}))
    checks.append(("saturating: no client error", not steady["client_errors"]))
    routing = steady["gateway_routing_p95_le_ms"]
    checks.append(("saturating: routing p95 <= 25 ms", routing is not None and routing <= 25))
    checks.append(
        (
            f"saturating: capacity above the paced rate ({steady['throughput_rps']} a second)",
            (steady["throughput_rps"] or 0) > rate,
        )
    )
    streamed = phase("saturating, streaming", stream=True)["summary"]
    checks.append(("streaming: no failed request", set(streamed["statuses"]) == {200}))

    if failures:
        # One request in four names a deployment that always fails.
        mixed = phase(
            "a failing upstream beside healthy traffic",
            choose_model=lambda n: "mock-503" if n % 4 == 0 else "tenax/auto",
        )
        statuses = mixed["summary"]["statuses"]
        failing = sum(v for k, v in statuses.items() if k != 200)
        checks.append(("failing upstream: healthy traffic still served", statuses.get(200, 0) > 0))
        checks.append(
            (
                "failing upstream: every refusal is retryable",
                failing > 0 and mixed["tally"].retryable_refusals == failing,
            )
        )
        opened = [
            value
            for (metric, _), value in mixed["after"].items()
            if metric == "tenax_provider_circuit_state" and value == 1.0
        ]
        checks.append(("failing upstream: its circuit opened", bool(opened)))

        def redis_outage() -> None:
            time.sleep(duration / 3)
            compose("stop", "redis")
            time.sleep(duration / 3)
            compose("start", "redis")

        outage = phase("Redis outage under load", during=redis_outage)
        tally: Tally = outage["tally"]
        refused = sum(v for k, v in tally.statuses.items() if k != 200)
        checks.append(("Redis outage: refused, not served ungoverned", refused > 0))
        checks.append(
            ("Redis outage: every refusal is retryable", tally.retryable_refusals == refused)
        )
        checks.append(("Redis outage: recovers", wait_ready(60) and served_once() == 200))

        def database_pause() -> None:
            time.sleep(duration / 3)
            compose("pause", "postgres")
            time.sleep(duration / 3)
            compose("unpause", "postgres")

        paused = phase("database paused under load", during=database_pause)
        tally = paused["tally"]
        refused = sum(v for k, v in tally.statuses.items() if k != 200)
        checks.append(("database pause: refused, not served unrecorded", refused > 0))
        checks.append(
            ("database pause: every refusal is retryable", tally.retryable_refusals == refused)
        )
        slowest = paused["summary"]["slowest_ms"] or 0
        checks.append(
            (
                f"database pause: no request waits out more than one database timeout "
                f"(slowest {slowest} ms <= {STALL_BOUND_MS} ms)",
                slowest <= STALL_BOUND_MS,
            )
        )
        checks.append(("database pause: recovers", wait_ready(60) and served_once() == 200))

    report["checks"] = {name: ok for name, ok in checks}
    print()
    for name, ok in checks:
        print(f"{'ok  ' if ok else 'FAIL'}  {name}")
    if out:
        Path(out).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"\nwrote {out}")
    return all(ok for _, ok in checks)
