# Load and failure tests

SPEC.md 16.3 states engineering hypotheses, not an SLA: AdaptiveRouter's own computation
p95 <= 25 ms, and the gateway's incremental overhead p95 <= 75 ms, excluding upstream model
time, "under representative local load". `tasks.py load` measures both on the
development stack, finds one gateway process's capacity, and checks that failures under
load are refused safely.

```bash
uv run scripts/tasks.py up
uv run scripts/tasks.py load --failures --duration 20 --rate 12 --concurrency 16 --out load.json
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

Two kinds of load (ADR 0042):

- **Paced** (open loop): requests arrive at `--rate` a second on average, with random
  (Poisson) spacing, from enough client threads that none waits on another, as
  independent users send them. This is the "representative local load" the overhead
  hypothesis is checked under, at the rate the [pilot envelope](pilot-envelope.md#how-much)
  supports.
- **Saturating** (closed loop): `--concurrency` clients each send their next request as
  soon as the last one is answered. This finds the process's capacity. Past capacity,
  requests wait their turn inside the process, so overhead grows with the queue whatever
  the code does; it is reported, not checked.

The gateway's figures come from its Prometheus histograms on the private listener, read
before and after each phase. A histogram gives a percentile as the upper bound of the
bucket it falls in, so the report says "<= 10 ms" for "between 5 and 10 ms". That is
enough to accept or reject a 25 ms or 75 ms hypothesis, which are bucket bounds.

## Phases and checks

| Phase | Traffic | Passes when |
|---|---|---|
| Warm-up | `tenax/auto`, non-streaming, saturating | (not checked) |
| Paced | the same, at `--rate` a second | every request `200`; routing p95 <= 25 ms; overhead p95 <= 75 ms |
| Saturating, non-streaming | the same, `--concurrency` clients | every request `200`; routing p95 <= 25 ms; capacity above the paced rate |
| Saturating, streaming | `stream: true` | every request `200` |
| A failing upstream (`--failures`) | one request in four names `mock-503`, a deployment that always answers 503 | healthy traffic is still served; every refusal is retryable; the failing deployment's circuit opens |
| Redis outage | Redis is stopped for the middle third, then started | requests are refused (not served without limits), every refusal is retryable, the gateway serves again afterwards |
| Database pause | PostgreSQL is paused for the middle third | requests are refused (not served unrecorded), every refusal is retryable, no request takes longer than 3 s (one database timeout and its other work, ADR 0044), the gateway serves again afterwards |

## Limits of this test

- One machine runs the clients, the gateway, PostgreSQL, Redis and the mock; they compete
  for CPU. A gateway on its own host does better, not worse.
- One gateway process. The gateway is stateless; more processes scale it, sharing
  PostgreSQL and Redis, which this test does not measure. Each process holds up to
  `DATABASE_POOL_SIZE` + `DATABASE_MAX_OVERFLOW` connections (30 by default); keep their
  sum under PostgreSQL's `max_connections`.
- The seeded catalog is small (a handful of deployments), within the hypothesis's "<= 20
  eligible deployments".
- The figures depend on the machine; the report records its environment. Re-run on the
  pilot's hardware before quoting a number.

## Results

### Phase 8, adaptive quality (2026-12-22)

At `1224eb0`, on a fresh stack (the machine below), `tasks.py load --failures --rate 12`
passed 19 of 19 on its first run:

| Phase | Requests | req/s | Statuses | End to end p50 / p95 / p99 (ms) | Slowest (ms) | Overhead p50 / p95 |
|---|---|---|---|---|---|---|
| Paced, 12 a second | 247 | 12.4 | 247 × 200 | 42 / 82 / 102 | 110 | <= 50 / **<= 75 ms** |
| Saturating, non-streaming | 1,225 | 60.7 | 1,225 × 200 | 250 / 323 / 513 | 672 | <= 250 / <= 500 ms |
| Saturating, streaming | 1,129 | 56.1 | 1,129 × 200 | 280 / 339 / 404 | 420 | <= 250 / <= 250 ms |
| A failing upstream (1 in 4) | 1,440 | 71.6 | 1,072 × 200, 368 × 503 | 236 / 272 / 331 | 580 | <= 250 / <= 500 ms |
| Redis stopped for a third | 982 | 48.9 | 726 × 200, 256 × 503 | 250 / 315 / 747 | 794 | <= 250 / <= 500 ms |
| PostgreSQL paused for a third | 859 | 42.6 | 818 × 200, 41 × 503 | 249 / 333 / 1,362 | **2,236** | <= 250 / <= 500 ms |

Routing p95 was under 0.5 ms in every phase.

Every request now also reads whether its policy has a canary and its project an approved
live shadow, in statements it already ran. To see what that costs, the gateway of `main`
(`b85140c`) and of this phase ran in turn on one stack and database, four runs each in the
order old, new, new, old, old, new, new, old (`--duration 30 --rate 12`). No canary or live
shadow was active. All eight runs passed.

| | Before | After |
|---|---|---|
| Paced at 12 a second, end to end p50 | 37.6, 37.3, 36.9, 38.2 ms | 40.7, 38.7, 39.3, 39.1 ms |
| Paced at 12 a second, end to end p95 | 72, 76, 71, 80 ms | 77, 79, 69, 74 ms |
| Saturating, non-streaming | 64.5, 65.7, 67.1, 57.4 req/s | 60.0, 60.4, 62.5, 62.8 req/s |
| Saturating, streaming | 54.6, 56.3, 56.4, 49.9 req/s | 52.9, 52.3, 52.8, 54.0 req/s |

A typical request takes about 2 ms longer (every run after is above every run before). The
p95 did not move. Throughput was 2 to 4% lower on average, which is within the spread of
the four runs before, so these runs do not show whether it changed. The cost of a request
in a running canary, or one sampled for live shadow, was not measured under load.

### Phase 7, a request waits out one database timeout (2026-12-19)

ADR 0044. First, one request at a time against a 60 s pause (`docker compose pause
postgres`), on the same machine as below: a stream from `mock-stream-slow` begun before
the pause (its records are written after `[DONE]`), a request whose attempt fails while
the database is paused (`mock-slow`, past its 1 s first-byte timeout), a new request sent
during the pause, and a readiness probe.

| During the pause | Before | After |
|---|---|---|
| Stream: from `[DONE]` to the end of the response | 7.0 s | 2.0 s |
| A request whose attempt failed, refused after | 20.3 s | 3.4 s (about 1.3 s of it the upstream) |
| A new request, refused after | 2.0 to 12.0 s | 2.0 s |
| Readiness, answered after | 4.0 to 14.0 s | 4.0 s (two probes of 2 s each) |

"Before" ranges over two runs: whether psycopg's cancellation added its 10 s depended on
which pooled connection a call was given. The gateway served normally as soon as
PostgreSQL resumed.

Then `tasks.py load --failures --duration 20 --rate 12 --concurrency 16`. All 19 checks
passed, the new one included.

| Phase | Requests | req/s | Statuses | End to end p50 / p95 / p99 (ms) | Slowest (ms) | Overhead p50 / p95 |
|---|---|---|---|---|---|---|
| Paced, 12 a second | 247 | 12.4 | 247 × 200 | 37 / 79 / 130 | 151 | <= 50 / **<= 75 ms** |
| Saturating, non-streaming | 1,423 | 70.7 | 1,423 × 200 | 220 / 273 / 340 | 353 | <= 250 / <= 250 ms |
| Saturating, streaming | 1,204 | 59.9 | 1,204 × 200 | 262 / 311 / 335 | 357 | <= 250 / <= 250 ms |
| A failing upstream (1 in 4) | 1,477 | 73.6 | 1,104 × 200, 373 × 503 | 229 / 282 / 315 | 669 | <= 250 / <= 500 ms |
| Redis stopped for a third | 1,064 | 52.9 | 785 × 200, 279 × 503 | 227 / 307 / 485 | 580 | <= 250 / <= 500 ms |
| PostgreSQL paused for a third | 947 | 47.0 | 912 × 200, 35 × 503 | 225 / 298 / 2,184 | **2,241** | <= 250 / <= 500 ms |

Routing p95 was under 0.5 ms in every phase. The database pause's p99 is now about one
timeout (2.2 s) where it was 7.3 s, and the slowest request of any status took 2.24 s.

A first version ran every database call in a task of its own (ADR 0044, "Not chosen"). It
bounded the waits as well, and failed the overhead check in both of its full load runs.
Each version was measured against the code before ADR 0044 on the same stack, swapping
the gateway image between runs: a 20 s saturating warm-up, then 20 s paced at 12 a
second, three alternating pairs each.

| Gateway | Overhead <= 75 ms | Mean overhead |
|---|---|---|
| Before ADR 0044 | 97.2%, 96.0%, 97.6% | 35.7, 40.5, 35.5 ms |
| A task per database call (not chosen) | 96.4%, 93.9%, 96.0% | 38.4, 41.4, 39.6 ms |
| Before ADR 0044 | 95.1%, 96.0%, 95.1% | 38.1, 37.0, 38.1 ms |
| A connection that closes on cancel (chosen) | 96.4%, 93.5%, 96.4% | 37.2, 39.9, 38.7 ms |

The task-per-call runs were slower than the run before each of them, by 2.6 ms on
average. The chosen version runs the old code unless a query is cancelled; it measured
0.9 ms slower on average, one pair faster and two slower, which is within what this host
varies by. Two 60 s paced runs at 12 a second on it gave 98.5% and 96.7% under 75 ms
(35 and 37 ms mean), as before the change (below).

The original code was also close to the threshold in this short phase right after a
saturating warm-up (95.1% to 97.6%), so a single `tasks.py load` run can fail its overhead
check on noise alone. The 60 s paced runs are the steadier measure.

### Phase 7, with the catalog cache (2026-12-19)

`tasks.py load --failures --duration 20 --rate 12 --concurrency 16`, on the same machine
as below, with `CATALOG_CACHE_SECONDS` at its default of 2 (ADR 0043). All 18 checks
passed.

| Phase | Requests | req/s | Statuses | End to end p50 / p95 / p99 (ms) | Routing p95 | Overhead p50 / p95 |
|---|---|---|---|---|---|---|
| Paced, 12 a second | 247 | 12.4 | 247 × 200 | 40 / 77 / 118 | <= 0.5 ms | <= 50 / **<= 75 ms** |
| Saturating, non-streaming | 1,169 | 58.0 | 1,169 × 200 | 269 / 327 / 372 | <= 0.5 ms | <= 250 / <= 500 ms |
| Saturating, streaming | 1,095 | 54.3 | 1,095 × 200 | 287 / 356 / 373 | <= 0.5 ms | <= 250 / <= 250 ms |
| A failing upstream (1 in 4) | 1,366 | 67.9 | 1,014 × 200, 352 × 503 | 257 / 305 / 356 | <= 0.5 ms | <= 250 / <= 500 ms |
| Redis stopped for a third | 887 | 44.0 | 621 × 200, 266 × 503 | 291 / 415 / 456 | <= 0.5 ms | <= 500 / <= 500 ms |
| PostgreSQL paused for a third | 800 | 39.7 | 789 × 200, 11 × 503 | 254 / 338 / 378 | <= 0.5 ms | <= 250 / <= 500 ms |

Paced runs of 60 s each, interleaved so that noise on the host falls on every rate (share
of requests with overhead <= 75 ms; the hypothesis holds where it is at least 95%):

| Rate | Mean overhead | <= 75 ms |
|---|---|---|
| 10 a second (two runs) | 33 to 34 ms | 99.0%, 98.4% |
| 12 a second (three runs) | 35 to 37 ms | 98.5%, 98.5%, 96.6% |
| 15 a second (three runs) | 38 ms | 97.3%, 95.9%, 96.6% |

Shorter runs (30 s) gave 92.7% at 20 a second and 89.0% at 25, which fail, and at 15 a
second 94.9%, 95.8%, 96.6% and once 84.8% (that run's mean was 60 ms against 38 in the
others, so probably something else on the host).

The cache measured on its own, on one stack, the gateway restarted with
`CATALOG_CACHE_SECONDS=0` in between:

| | Cache off | Cache 2 s |
|---|---|---|
| One client: mean gateway overhead | 30.4 ms | 25.3 ms |
| 16 saturating clients | 56.5 req/s | 64.3 req/s |
| Paced 15 a second, 30 s: mean overhead / <= 75 ms | 46.5 ms / 90.1% | 37.3 ms / 95.8% |

What it shows:

- **Overhead p95 <= 75 ms: met up to about 15 requests a second per process** (it was
  about 12 without the cache), not at 20. The pilot envelope supports 12.
- **Capacity**: one process serves 58 to 64 requests a second.
- Failures were refused safely, as in the run below. In this run's database pause no
  request was held for long (p99 378 ms); the hold described below was fixed afterwards
  (ADR 0044, above).
- Off-path telemetry was dropped at saturation (841 records in the saturating phase),
  none in the paced phase.

### Phase 7, after the efficiency changes, before the catalog cache (2026-12-12)

`tasks.py load --failures --duration 20 --rate 10 --concurrency 16` on the development
stack. The machine: Windows 11, AMD Family 25 (16 logical CPUs), Docker 29.10.1 (Docker
Desktop, 16 CPUs and 12 GB given to its VM), Python 3.13.7. Routing and overhead are
upper bucket bounds from the gateway's histograms; end to end is the clients' own timing.
All 18 checks passed.

| Phase | Requests | req/s | Statuses | End to end p50 / p95 / p99 (ms) | Routing p95 | Overhead p50 / p95 |
|---|---|---|---|---|---|---|
| Paced, 10 a second | 210 | 10.6 | 210 × 200 | 42 / 82 / 101 | <= 0.5 ms | <= 50 / **<= 75 ms** |
| Saturating, non-streaming | 1,057 | 52.6 | 1,057 × 200 | 286 / 407 / 584 | <= 0.5 ms | <= 500 / <= 500 ms |
| Saturating, streaming | 958 | 47.6 | 958 × 200 | 329 / 400 / 509 | <= 0.5 ms | <= 250 / <= 250 ms |
| A failing upstream (1 in 4) | 1,230 | 61.3 | 912 × 200, 318 × 503 | 273 / 386 / 430 | <= 0.5 ms | <= 500 / <= 500 ms |
| Redis stopped for a third | 936 | 46.5 | 686 × 200, 250 × 503 | 262 / 347 / 511 | <= 0.5 ms | <= 250 / <= 500 ms |
| PostgreSQL paused for a third | 751 | 37.2 | 746 × 200, 5 × 503 | 271 / 368 / 7,339 | <= 0.5 ms | <= 250 / <= 500 ms |

Paced runs of 30 s each, at several rates (share of requests with overhead <= 75 ms; the
hypothesis holds where it is at least 95%):

| Rate | Mean overhead | <= 75 ms |
|---|---|---|
| 10 a second (three runs) | 38 to 41 ms | 96.1%, 96.1%, 98.4% |
| 12 a second | 41 ms | 95.5% |
| 15 a second | 43 ms | 93.1% (fails) |

What it shows:

- **Routing p95 <= 25 ms: met** everywhere (every decision in the first bucket, under
  0.5 ms).
- **Overhead p95 <= 75 ms: met at up to about 12 requests a second per process**, not at
  15. One request alone costs about 27 ms of gateway time. Requests that overlap share one
  event loop, and each of a request's ~25 round trips to PostgreSQL and Redis then waits
  behind the other requests' work, so the overhead grows with overlap well before the
  process is busy. Fewer round trips or less CPU per request would move this; both are
  follow-up work (see below).
- **Capacity**: one process serves 53 to 61 requests a second (it was 34 before these
  changes), at one CPU.
- **Failures were refused safely**, as before: every non-200 was a structured, retryable
  `503`, the failing deployment's circuit opened, governed requests were refused while
  Redis was down rather than served without limits, and requests that could not be
  recorded were refused.
- **A database stall can hold a request already in flight for about 7 s** (the p99 of
  the pause phase). The same happens with connection pre-ping on (measured), so it is not
  new. ADR 0044 later found the cause: the attempt record's 5 s limit and the ledger
  close's 2 s in a row, with psycopg's cancellation able to add up to 10 s to each. It
  now waits out one 2 s timeout at most (above).
- **Off-path telemetry is dropped at saturation** (660 records in the saturating phase,
  none in the paced one). Those are output-token observations, key last-used times and
  shadow decisions (ADR 0034); requests, attempts, spend and decisions were all written.

### What changed the figures (ADR 0042)

Profiling the gateway under load (py-spy, from a sidecar container) showed about 30 ms of
CPU per request at saturation, most of it in database access. Measured one change at a
time with 16 saturating clients:

| Change | req/s | Mean overhead, one client |
|---|---|---|
| Before | 44 | 32 ms |
| Pool sized to the process (20 + 10, was SQLAlchemy's 5 + 10): no connection opened per request | 53 | |
| The catalog statement built once, with bound parameters | 55 | |
| Reads without a transaction (no `BEGIN`/`ROLLBACK` round trips) | 56 | 32 ms |
| No pre-ping on every checkout | 57 to 61 | 27 ms |

(The load test's own figures are lower than these, which come from a lighter client.)

The next step, caching each project's catalog for a short time, was the owner's decision
against ADR 0019; it is ADR 0043, measured above. Left for later: fewer, combined reads in
the routing snapshot, fewer write transactions per request, building the remaining
statements once.

### Phase 7, first run (before the efficiency changes)

The same command with 16 closed-loop clients and no paced phase: one process saturated at
about 34 requests a second, and the overhead p95 at saturation (then the only steady
phase) was <= 1,000 ms, so the hypothesis failed. That run's failure phases passed as
above.
