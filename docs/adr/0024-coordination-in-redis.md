# ADR 0024: Rate limits, concurrency and circuit breakers in Redis, failing closed

- Status: Accepted
- Date: 2026-12-11

## Context

Key RPM/TPM limits, deployment concurrency ceilings, provider rate caps and circuit
breakers must hold across every gateway instance (SPEC.md 8.3, 10.4, 12.3). Redis was in
the Compose stack but unused. SPEC.md 8.4 says a Redis outage must not mean unlimited
traffic.

## Decision

`app/coordination/` holds all shared, short-lived state in Redis, through four Lua
scripts that each run atomically (`scripts.py`), behind a `Coordinator` protocol
(`state.py`, `admission.py`):

- **Key limits** (`tenax:{key:<id>}:...`): requests per minute and tokens per minute as
  sliding windows over two fixed 60 s counters, and requests in progress as a leased set
  (a sorted set of lease ids with expiry, so a crashed gateway's slots expire). Tokens are
  charged at admission as the input estimate plus `max_tokens`, and corrected to the
  reported usage when the request ends. A refused request counts against nothing. Over a
  limit: `429 RATE_LIMITED`, retryable, with `Retry-After`.
- **Deployment capacity** (`tenax:{deployment:<id>}:...`): a leased concurrency set
  (the deployment's `max_concurrency`, or `DEPLOYMENT_DEFAULT_MAX_CONCURRENCY` because
  unknown is not unlimited, SPEC.md 6.1) and an optional requests-per-minute cap. A full
  deployment is skipped for the next eligible one, never queued.
- **Circuit breakers**, per deployment: closed, open, half-open. Within a tumbling window
  (`CIRCUIT_WINDOW_SECONDS`), once `CIRCUIT_MIN_SAMPLES` calls have finished and the
  failure share reaches `CIRCUIT_FAILURE_RATIO`, the circuit opens for
  `CIRCUIT_COOLDOWN_SECONDS`; then at most `CIRCUIT_HALF_OPEN_PROBES` calls at once test
  it. Failures are timeouts, unavailability (5xx, 429, 529), malformed responses and
  interrupted streams. A provider's rejection of the request, a client disconnect and a
  cancellation are neutral: they say nothing about the deployment's health. The router
  reads open circuits into its snapshot and leaves those deployments out
  (`CIRCUIT_OPEN`, ADR 0014's explanation schema, version 2); when that leaves nothing,
  the answer is `503 UPSTREAM_UNAVAILABLE` with `Retry-After` set to the cooldown.
- **Failing closed.** Every coordination call has a short timeout
  (`REDIS_TIMEOUT_SECONDS`). If Redis cannot be reached, governed requests are refused
  with a retryable `503`, and `/health/ready` reports `coordination: failed`, so a load
  balancer stops sending traffic to the instance. There is no unlimited fallback mode.
- Keys are hash-tagged per key and per deployment so the scripts stay on one slot of a
  Redis Cluster. Every key has a TTL. Persistence is off: losing Redis resets counters
  and circuits, which is safe because nothing in it is spend (ADR 0025).

## Consequences

- Readiness now depends on Redis as well as the gateway's own database. AGENTS.md said
  readiness depends on the database only; that sentence is updated. It still never
  depends on any provider's health.
- A Redis restart briefly forgets which circuits were open and how much of each window
  was used. Limits are re-learned within a window; a failing deployment re-opens its
  circuit after `CIRCUIT_MIN_SAMPLES` failures.
- Tests use `fakeredis` with Lua support, so the scripts themselves are exercised, not a
  stand-in; the smoke test stops the real Redis to prove the outage path.
