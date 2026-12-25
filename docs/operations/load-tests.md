# Load and failure tests

SPEC.md 16.3 states engineering hypotheses, not an SLA: AdaptiveRouter's own computation
p95 <= 25 ms, and the gateway's incremental overhead p95 <= 75 ms, excluding upstream model
time, "under representative local load". `tasks.py load` measures both on the
development stack, finds one gateway process's capacity, and checks that failures under
load are refused safely.

```bash
uv run scripts/tasks.py up
uv run scripts/tasks.py load --failures --duration 20 --rate 20 --concurrency 16 --out load.json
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
  supports. It lasts at least 60 s, whatever `--duration` says, and starts after 10 s of
  rest ([why](#why-the-paced-phase-lasts-a-minute)).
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
| Paced | the same, at `--rate` a second, for at least 60 s after a rest | every request `200`; routing p95 <= 25 ms; overhead p95 <= 75 ms (the report gives the share of requests within it) |
| Saturating, non-streaming | the same, `--concurrency` clients | every request `200`; routing p95 <= 25 ms; capacity above the paced rate |
| Saturating, streaming | `stream: true` | every request `200` |
| A failing upstream (`--failures`) | one request in four names `mock-503`, a deployment that always answers 503 | healthy traffic is still served; every refusal is retryable; the failing deployment's circuit opens |
| Redis outage | Redis is stopped for the middle third, then started | requests are refused (not served without limits), every refusal is retryable, the gateway serves again afterwards |
| Database pause | PostgreSQL is paused for the middle third | requests are refused (not served unrecorded), every refusal is retryable, no request takes longer than 3 s (one database timeout and its other work, ADR 0044), the gateway serves again afterwards |

## Why the paced phase lasts a minute

The check allows one request in twenty over 75 ms. Slow requests come in bursts, a few
that overlap or a short stall of the host, so in 20 s at 12 a second (about 240 requests)
two or three bursts decide the answer. The phase also began the moment a saturating
warm-up ended. On the code before ADR 0045, with the same arrivals every time, the same
gateway gave:

| Paced phase, 12 a second, after a 20 s warm-up | Overhead <= 75 ms | Mean overhead |
|---|---|---|
| 20 s, at once (as it was) | 98.0%, 95.6%, 96.8%, 96.8%, 95.1% | 36 to 40 ms |
| 20 s, after 10 s of rest | 95.1%, 97.6%, 98.8%, 98.0%, 94.7% (fails) | 36 to 41 ms |
| 60 s, at once | 96.6%, 96.8%, 98.4%, 94.6% (fails) | 37 to 40 ms |
| 60 s, after 10 s of rest (as it is now) | 98.1%, 99.3%, 98.2%, 97.8%, 97.4% | 35 to 38 ms |

Each change alone still left one run below the limit. With both, five runs stayed within two
points of each other and more than two points clear of it. These are few runs, and the "60 s,
at once" ones were made after the others, not between them. The code since ADR 0045 is
further from the limit: 99.6% to 100% in nine runs of the first, second and last kinds.

## Limits of this test

- The seeded project has no budget, and its key has no limits, so `tasks.py load` does not
  exercise either. A budget has its own cost: the results below include runs with one.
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

### Phase 8 with fewer round trips per request (2026-12-25)

At `993db49`, which joins the two sections below, on the same machine. The canary and live
shadow reads are parts of the one statement of ADR 0045. `tasks.py load --failures` ran
once at each rate, one after the other on a stack that was fresh for the first. Both passed
19 of 19:

| | `--rate 12` | `--rate 20` |
|---|---|---|
| Paced: requests, overhead <= 75 ms | 738, 100% | 1,231, 100% |
| Paced: end to end p50 / p95 / p99 | 19 / 28 / 39 ms | 19 / 33 / 44 ms |
| Saturating, non-streaming | 127.2 req/s | 123.6 req/s |
| Saturating, streaming | 93.6 req/s | 90.3 req/s |
| A failing upstream (1 in 4) | 1,766 × 200, 592 × 503 | 1,982 × 200, 671 × 503 |
| Redis stopped for a third | 1,267 × 200, 304 × 503 | 1,325 × 200, 314 × 503 |
| PostgreSQL paused for a third | 1,458 × 200, 41 × 503 | 1,582 × 200, 42 × 503 |
| Slowest request in that pause | 2,115 ms | 2,123 ms |

Routing p95 was under 0.5 ms in every phase.

What this phase adds to a request was then measured again as below, against the gateway of
`main` with ADR 0045 (`0846098`): four runs each on one stack and database, in the order
main, this, this, main, main, this, this, main (`--rate 20`). No canary or live shadow was
active. All eight runs passed.

| | `main` | With Phase 8 |
|---|---|---|
| Paced at 20 a second, end to end p50 | 20.9, 19.6, 20.0, 20.4 ms | 21.7, 20.8, 19.8, 19.7 ms |
| Paced at 20 a second, end to end p95 | 38, 31, 33, 31 ms | 36, 36, 32, 31 ms |
| Overhead <= 75 ms | 100% in all four | 99.8%, 99.9%, 100%, 100% |
| Saturating, non-streaming | 107.5, 121.3, 111.2, 124.6 req/s | 104.6, 118.6, 128.2, 126.6 req/s |
| Saturating, streaming | 87.8, 91.3, 92.7, 91.0 req/s | 84.3, 92.6, 96.4, 96.1 req/s |

These runs show no cost: the two sets overlap in every row, and the mean p50 differs by
0.3 ms where runs of the same code differ by up to 2 ms. A cost smaller than that would not
be seen. The cost of a request in a running canary, or one sampled for live shadow, is still
not measured under load.

### Phase 8, before ADR 0045 (2026-12-22)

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

### Fewer round trips per request (2026-12-22)

ADR 0045, on the same machine as below (Docker 29.10.1). Old code (`b85140c`) and new ran on
one stack with its own database, by swapping the gateway image between alternating runs:
three pairs, each a 15 s saturating warm-up, 15 s of rest, one client alone for 20 s, 60 s
paced at each rate, then 15 s saturating. Both sides of a pair got the same arrivals. All
232,000 requests of the comparison were answered `200`.

Share of requests with overhead <= 75 ms (the hypothesis holds where it is at least 95%):

| | Old | New | Old, mean | New, mean |
|---|---|---|---|---|
| **No budget** (the seeded project) | | | | |
| 12 a second | 98.6%, 100%, 99.2% | 99.9%, 100%, 100% | 31 to 33 ms | 14 to 15 ms |
| 15 a second | 99.3%, 98.2%, 97.4% | 100%, 100%, 100% | 32 to 35 ms | 14 to 15 ms |
| 20 a second | 96.4%, 96.6%, 97.0% | 99.9%, 100%, 99.8% | 36 ms | 15 ms |
| 25 a second | 95.7%, **93.1%, 94.2%** | 100%, 100%, 100% | 39 to 41 ms | 14 to 16 ms |
| 30, 35 and 40 a second (two runs each) | not run | 99.8% to 100% | | 15 to 17 ms |
| **One hard monthly budget** | | | | |
| 12 a second | **93.2%, 91.5%, 94.1%** | 98.9%, 99.6%, 100% | 55 to 57 ms | 20 to 21 ms |
| 15 a second | **92.7%, 86.7%, 87.4%** | 98.9%, 100%, 100% | 56 to 61 ms | 19 to 21 ms |
| 20 a second | **73.2%, 75.3%, 78.1%** | 99.2%, 99.8%, 99.8% | 67 to 73 ms | 19 to 21 ms |
| 30, 35 and 40 a second (two runs each) | not run | 99.7% to 100% | | 20 to 22 ms |

| | Old | New |
|---|---|---|
| One client alone, mean overhead, no budget | 24.6, 25.8, 25.4 ms | 14.0, 12.8, 12.0 ms |
| One client alone, mean overhead, a budget | 43.5, 45.1, 46.5 ms | 15.3, 15.6, 15.6 ms |
| 16 saturating clients, no budget | 66, 68, 68 req/s | 118, 127, 125 req/s |
| 16 saturating clients, a budget | 46, 45, 46 req/s | 107, 105, 107 req/s |

What it shows:

- **Overhead p95 <= 75 ms: met at every rate measured, up to 40 requests a second per
  process**, with and without a budget. No limit was found; higher rates were not tried.
  The pilot envelope supports 20.
- **With a hard budget the old code did not meet it even at 12 a second**, the rate the
  envelope supported. Nobody had measured it: the load test's project has no budget. Part
  of that cost grew with use, because every reservation summed the project's costs of the
  period: about 86,000 to 113,000 rows during these runs, and 57 ms for one traced request
  later, at about 260,000. The new code reads that sum once per period.
- The old code did better here than in the runs of 2026-12-19, when it failed at 20 a second
  in shorter runs. The host differs from day to day; only runs of one comparison can be
  set against each other.
- **Off-path telemetry is still dropped at saturation**, and more of it, since more requests
  are served: about 1,900 to 2,100 of some 3,700 records in 15 s without a budget, against
  about 600 of 2,000. None was dropped in any paced run, up to 40 a second.

Each change was then measured in turn, as an image of its own on top of the one before,
three rounds with the order reversed in the second:

| | Alone, no budget | Saturated, no budget | Alone, a budget | Saturated, a budget |
|---|---|---|---|---|
| Before | 26.1, 26.1, 26.2 ms | 67, 64, 63 req/s | 48.8, 51.6, 51.3 ms | 46, 46, 46 req/s |
| Routing state in one statement | 23.0, 25.1, 26.4 ms | 79, 61, 64 req/s | 45.5, 47.6, 47.9 ms | 55, 54, 54 req/s |
| Rows written together, last attempt with the outcome, no reservation without a budget | 13.1, 14.7, 14.1 ms | 115, 108, 117 req/s | 18.4, 18.1, 18.2 ms | 80, 80, 83 req/s |
| Prepared statements kept | 12.7, 12.9, 13.2 ms | 122, 128, 115 req/s | 17.1, 17.3, 17.2 ms | 80, 83, 81 req/s |
| Off-path telemetry in one statement | 12.2, 12.4, 12.6 ms | 117, 105, 123 req/s | 17.3, 17.7, 17.8 ms | 83, 84, 81 req/s |
| Holds and settlements in one statement | not run (no budget, no hold) | | 15.2, 15.6, 16.3 ms | 107, 104, 106 req/s |

The writes and the holds made most of the difference. The combined read helped in every
round with a budget, but clearly in only one of three without, so there its effect is within
the noise. Keeping prepared statements took about 1 ms off a request on its own and nothing
clear off a saturated process. The telemetry change made no difference to latency beyond the
noise; without a budget it cut the gateway's CPU for a request on its own from about 18 to
15 ms.

A stalled database was compared too: PostgreSQL paused for 6 s under 16 saturating clients,
twice for each, with a hard budget. The slowest request took 2.4 s on the old code and 2.2 s
on the new, and every request in the ledger had its decision. The requests left `in_progress`
without an attempt were 9 and 9 on the old code, 7 and 7 on the new; requests answered `200`
but not closed in the ledger were 6 and 6, then 2 and 2.

Then the whole test on a fresh stack, `tasks.py load --failures`, once at `--rate 12` and
once at 20. All 19 checks passed both times. At 12 a second 99.7% of requests were within
75 ms, at 20 all of them. The run at 20:

| Phase | Requests | req/s | Statuses | End to end p50 / p95 / p99 (ms) | Slowest (ms) | Overhead p50 / p95 |
|---|---|---|---|---|---|---|
| Paced, 20 a second for 60 s | 1,231 | 20.5 | 1,231 × 200 | 19 / 30 / 47 | 60 | <= 25 / **<= 25 ms** |
| Saturating, non-streaming | 2,509 | 125.0 | 2,509 × 200 | 125 / 152 / 196 | 226 | <= 100 / <= 250 ms |
| Saturating, streaming | 1,926 | 95.9 | 1,926 × 200 | 163 / 198 / 218 | 237 | <= 75 / <= 100 ms |
| A failing upstream (1 in 4) | 2,739 | 136.3 | 2,051 × 200, 688 × 503 | 121 / 143 / 211 | 425 | <= 100 / <= 250 ms |
| Redis stopped for a third | 1,769 | 88.1 | 1,446 × 200, 323 × 503 | 124 / 146 / 211 | 542 | <= 100 / <= 250 ms |
| PostgreSQL paused for a third | 1,726 | 86.1 | 1,683 × 200, 43 × 503 | 119 / 150 / 1,234 | **2,108** | <= 100 / <= 250 ms |

Routing p95 was under 0.5 ms in every phase.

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
saturating warm-up (95.1% to 97.6%), so a single `tasks.py load` run could fail its overhead
check on noise alone. The phase has since been [made longer](#why-the-paced-phase-lasts-a-minute).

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
against ADR 0019; it is ADR 0043, measured above. What was then left for later (combined
reads in the routing snapshot, fewer write transactions per request, the remaining
statements built once) is ADR 0045, also above.

### Phase 7, first run (before the efficiency changes)

The same command with 16 closed-loop clients and no paced phase: one process saturated at
about 34 requests a second, and the overhead p95 at saturation (then the only steady
phase) was <= 1,000 ms, so the hypothesis failed. That run's failure phases passed as
above.
