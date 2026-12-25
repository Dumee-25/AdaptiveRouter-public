# ADR 0042: Measuring the gateway's overhead, and what made it cheaper

- Status: Accepted
- Date: 2026-12-12

## Context

SPEC.md 16.3 hypothesises a gateway incremental overhead p95 <= 75 ms "under
representative local load", and asks that the measurement be defined precisely. The first
Phase 7 load test (ADR 0033's metrics, `tasks.py load`) drove 16 clients that each sent
the next request the moment the last was answered. Against a mock upstream that answers at
once, that is saturation: one gateway process served about 34 requests a second at one
full CPU, requests queued inside it, and the overhead p95 was <= 1,000 ms. At saturation
the overhead grows with the queue whatever the code does, so that phase could not test the
hypothesis, and it did not say how much load the pilot can take.

Profiling the process under load (py-spy from a sidecar container sharing its process
namespace, so the gateway image keeps its hardening) put about 30 ms of CPU on each
request, most of it in database access:

- the pool was SQLAlchemy's default (5 connections + 10 overflow). A request and the
  off-path recorder each hold a connection, so with 16 requests at once about one request
  in two opened a new PostgreSQL connection (a backend fork) and closed it again;
- read-only lookups ran inside implicit transactions: a `BEGIN` and a `ROLLBACK` round
  trip around every read;
- every checkout tested the connection with a round trip (`pool_pre_ping`), about 4 ms a
  request;
- SQLAlchemy built every statement, and its cache key, on every call; the catalog
  statement alone cost 0.4 ms to build.

## Decision

**Measurement.** `tasks.py load` has two kinds of phase:

- a *paced* (open-loop) phase: requests arrive at `--rate` a second with Poisson spacing,
  from enough client threads that none waits on another. The overhead hypothesis is
  checked here, at the rate the pilot envelope supports (10 a second per process);
- *saturating* (closed-loop) phases, which find the process's capacity and carry the
  failure tests. Their overhead is reported, not checked; the capacity must exceed the
  paced rate.

The overhead itself is unchanged: arrival to the response (or first chunk), minus the
upstream's time to first byte, for requests served on their first attempt.

**Efficiency**, each measured on its own (`docs/operations/load-tests.md`):

- the pool is sized to the process: `DATABASE_POOL_SIZE` 20, `DATABASE_MAX_OVERFLOW` 10;
- reads on the request path (keys, the routing snapshot, the catalog) use an autocommit
  view of the same engine. Under READ COMMITTED every statement takes its own snapshot
  either way, so they see the same data, without two round trips;
- `DATABASE_PRE_PING` is off by default. Restarting PostgreSQL under load behaved the same
  with it on and off: requests were refused (retryable `503`) while the database was down,
  the first failure discarded the pool, and the gateway served normally right after.
  `DATABASE_POOL_RECYCLE_SECONDS` (30 minutes) bounds a connection's age instead;
- the catalog statement is built once, with bound parameters.

One process now serves 53 to 61 requests a second, and the overhead p95 is <= 75 ms up to
about 12 a second; the pilot envelope supports 10 a second per process.

## Consequences

- The hypothesis is met at the supported rate, not at saturation, and the report says
  which is which. Changing the supported rate means re-running `load --rate`.
- What limits the overhead now is the ~25 round trips a request makes to PostgreSQL and
  Redis: overlapping requests share one event loop, and every round trip waits behind the
  others' work. The next steps, in order of expected effect: a short-lived per-project
  catalog cache (ADR 0019 read the catalog on every request so that a change applied at
  once; relaxing that was the owner's decision, made in ADR 0043), fewer and combined
  reads in the routing snapshot, fewer write transactions per request, the remaining
  statements built once (ADR 0045 does these three).
- A database stall could hold a request already in flight for about 7 s. Measured the
  same with pre-ping on, so not caused by this change; ADR 0044 found the causes (two
  timeouts in a row, and psycopg's cancellation running inside each) and bounded it to
  one timeout.
- Each gateway process holds up to 30 connections; with several processes, PostgreSQL's
  `max_connections` (100 by default) has to cover them, the control API and the jobs.
