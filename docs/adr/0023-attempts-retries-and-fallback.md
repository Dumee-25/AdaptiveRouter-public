# ADR 0023: Attempts: bounded retries and fallback before the first byte

- Status: Accepted
- Date: 2026-12-11

## Context

Until Phase 4 the gateway made exactly one upstream call per request. The policy's
`reliability` section (`max_total_attempts`, `retry_transient_statuses`,
`fallback_before_first_byte`) was validated and stored, and the router already returned a
ranking of eligible backups, but nothing acted on them. SPEC.md sections 8.1 to 8.4 and
14.2 ask for bounded retries, pre-stream fallback across providers, a recorded chain of
attempts, and retry cost that is never ignored.

## Decision

`app/execution/attempts.py` turns one routing decision into an ordered plan and runs it.

- **The plan.** The selected deployment first, then the decision's ranking of eligible
  backups, but only for `tenax/auto` and `tenax/<task-class>` with
  `fallback_before_first_byte` on. A request that names an alias is never served by a
  different model. Every backup already satisfied every hard constraint in the same
  decision (SPEC.md 8.2); nothing is loosened to find one. Each target must also pass its
  adapter's request mapping: a backup that cannot express the request (for example a
  `developer` message on the Anthropic adapter) is left out, never mangled.
- **What is retried.** An error that is retryable (timeout, connection failure, 5xx, 429,
  529) and, when the upstream answered, whose status is in the policy's
  `retry_transient_statuses`. A 400, 401, 404 or 422, or a malformed body, stops the
  request: there is no blind fallback after a rejection (SPEC.md 8.4).
- **Fallback before retry.** After a transient failure the next distinct target is
  tried; the same deployment is retried only when none is left, after its `Retry-After`
  or an exponential backoff (`RETRY_BACKOFF_SECONDS`, doubled, capped at 2 s). If that
  wait would pass the request's deadline the gateway does not wait (SPEC.md 8.4: a
  `Retry-After` beyond the deadline skips the retry).
- **Bounds.** At most `max_total_attempts` upstream calls; one overall deadline
  (`constraints.deadline_ms`) of which each attempt's timeouts take only what is left.
  Each attempt reserves its own cost upper bound against the budget before it is sent,
  and the policy's `max_estimated_request_cost_usd` caps the sum of what earlier attempts
  cost plus the next one's upper bound, so retries are paid for, never ignored
  (SPEC.md 14.2).
- **Skips are recorded, not counted.** A target held back by an open circuit, a full
  concurrency limit, a provider rate cap or the budget is recorded as an attempt with
  outcome `skipped` and a reason, and does not use up an attempt.
- **Streams.** A stream's first chunk is read before the response starts (ADR 0012), so
  everything up to it, time to first byte included, can fall back. After it there is no
  retry and no fallback: a failure is an in-stream `STREAM_INTERRUPTED` and no `[DONE]`.
  A partial stream is never resumed from another provider.
- **The final error** is the last provider error, mapped as before; when nothing was
  sent because every target was skipped, `BUDGET_EXCEEDED` (429) if a budget held it back,
  otherwise `UPSTREAM_UNAVAILABLE` (503) with the soonest `Retry-After`.

Each attempt is recorded in `upstream_attempts` with `kind` `initial`, `retry` or
`fallback` (ADR 0025). Response headers name the deployment that served.

## Consequences

- One request can cost up to `max_total_attempts` upstream calls; the policy controls it,
  and the budget and cost cap see each one.
- Naming an alias opts out of fallback. A caller who wants resilience uses `tenax/auto`.
- An alias that maps several deployments in priority order still serves through its first
  usable one; its other deployments are not yet a failover order within the alias. The
  router's candidates are aliases, so that would need the plan to expand an alias into
  its deployments, which is left for later.
- Fallback order is the router's ranking, so a fallback is explained by the same stored
  decision as the first choice.
