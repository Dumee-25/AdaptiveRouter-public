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

Recorded by the Phase 7 run; see the end of this section for the environment.

_Not run yet in this branch: the Docker daemon was not reachable while it was written._
