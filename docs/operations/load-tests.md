# Load and failure tests

SPEC.md 16.3 states engineering hypotheses, not an SLA: AdaptiveRouter's own computation
p95 <= 25 ms, and the gateway's incremental overhead p95 <= 75 ms, excluding upstream model
time. `tasks.py load` measures both on the development stack and checks that failures
under load are refused safely.

```bash
uv run scripts/tasks.py up
uv run scripts/tasks.py load --failures --duration 20 --concurrency 16 --out load.json
```

Nothing billable is called: the traffic goes to the bundled mock upstream through the
seeded project's policy, with the published development key.

## What is measured, precisely

- **Routing**: `tenax_gateway_routing_seconds`, the time AdaptiveRouter spends on one
  decision (candidate filtering, scoring, explanation), excluding authentication, the
  database reads that build its snapshot, and the upstream.
- **Overhead**: `tenax_gateway_overhead_seconds`, for requests served on their first
  attempt: from the request's arrival to the response handed back (non-streaming) or the
  first chunk sent (streaming), minus the upstream's own time to that point. It includes
  authentication, the catalog and policy reads, routing, the synchronous ledger and
  decision insert (ADR 0034), the budget reservation, rate-limit checks in Redis and
  shaping the request and response.
- **End to end**: the clients' own timing, including the mock upstream (which answers at
  once) and loopback networking. Useful as a sanity check, not as the hypothesis.

The gateway's figures come from its Prometheus histograms on the private listener, read
before and after each phase. A histogram gives a percentile as the upper bound of the
bucket it falls in, so the report says "<= 10 ms" for "between 5 and 10 ms". That is
enough to accept or reject a 25 ms or 75 ms hypothesis, which are bucket bounds.

## Phases and checks

| Phase | Traffic | Passes when |
|---|---|---|
| Warm-up | `tenax/auto`, non-streaming | (not checked) |
| Steady, non-streaming | the same | every request `200`; routing p95 <= 25 ms; overhead p95 <= 75 ms |
| Steady, streaming | `stream: true` | every request `200` |
| A failing upstream (`--failures`) | one request in four names `mock-503`, a deployment that always answers 503 | healthy traffic is still served; every refusal is retryable; the failing deployment's circuit opens |
| Redis outage | Redis is stopped for the middle third, then started | requests are refused (not served without limits), every refusal is retryable, the gateway serves again afterwards |
| Database pause | PostgreSQL is paused for the middle third | requests are refused (not served unrecorded), every refusal is retryable, the gateway serves again afterwards |

## Limits of this test

- One machine runs the clients, the gateway, PostgreSQL, Redis and the mock; they compete
  for CPU. A gateway on its own host does better, not worse.
- One gateway process. The gateway is stateless; more processes scale it, sharing
  PostgreSQL and Redis, which this test does not measure.
- The seeded catalog is small (a handful of deployments), within the hypothesis's "<= 20
  eligible deployments".
- The figures depend on the machine; the report records its environment. Re-run on the
  pilot's hardware before quoting a number.

## Results

Phase 7 run, 2026-12-12: `tasks.py load --failures --duration 20 --concurrency 16` on a
fresh development stack. The machine: Windows 11, AMD Family 25 (16 logical CPUs), Docker
29.10.1 (Docker Desktop, 16 CPUs and 12 GB given to its VM), Python 3.13.7. Routing and
overhead are upper bucket bounds from the gateway's histograms; end to end is the clients'
own timing.

| Phase | Requests | req/s | Statuses | End to end p50 / p95 / p99 (ms) | Routing p95 | Overhead p50 / p95 |
|---|---|---|---|---|---|---|
| Steady, non-streaming | 685 | 33.9 | 685 × 200 | 464 / 578 / 647 | <= 0.5 ms | <= 500 / <= 1000 ms |
| Steady, streaming | 581 | 28.5 | 581 × 200 | 552 / 678 / 733 | <= 0.5 ms | <= 500 / <= 500 ms |
| A failing upstream (1 in 4) | 720 | 35.6 | 533 × 200, 187 × 503 | 477 / 595 / 670 | <= 0.5 ms | <= 500 / <= 1000 ms |
| Redis stopped for a third | 620 | 30.5 | 415 × 200, 205 × 503 | 457 / 616 / 737 | <= 0.5 ms | <= 500 / <= 1000 ms |
| PostgreSQL paused for a third | 430 | 21.2 | 418 × 200, 12 × 503 | 487 / 639 / 721 | <= 0.5 ms | <= 500 / <= 1000 ms |

The same stack with fewer clients (8 s each):

| Clients | req/s | End to end p50 / p95 (ms) | Overhead p95 |
|---|---|---|---|
| 1 | 22.4 | 44 / 49 | <= 50 ms |
| 4 | 34.5 | 111 / 139 | <= 250 ms |

What it shows:

- **Routing p95 <= 25 ms: met** by a wide margin (every decision in the first bucket,
  under 0.5 ms).
- **Overhead p95 <= 75 ms: met for one client, not met under concurrent load.** One
  gateway process saturates at about **34 requests a second**: `docker stats` during the
  run showed the gateway at 100% of one CPU (about 30 ms of CPU per request) and PostgreSQL
  at about 70%. Beyond that, requests queue inside the process, and the overhead the
  histogram measures is mostly that wait. Finding where the 30 ms goes (the per-request
  catalog and policy reads, the synchronous ledger and decision insert, JSON and
  validation) is follow-up work; more gateway processes are the immediate remedy.
- **Failures were refused safely.** Every non-200 in every phase was a structured,
  retryable `503`; no client error, no hang. The failing deployment's circuit opened and
  the healthy traffic beside it kept being served. With Redis stopped, governed requests
  were refused rather than served without limits. With PostgreSQL paused, requests were
  refused rather than served unrecorded, and the gateway served again within a second of
  each dependency returning.
- **Off-path telemetry was dropped under saturation**: 809 records in the steady
  non-streaming phase (none at 1 or 4 clients). Those are output-token observations, key
  last-used times and shadow decisions (ADR 0034); requests, attempts, spend and decisions
  were all written.

The pilot's supported load follows from this: see the
[pilot operating envelope](pilot-envelope.md#how-much).
