# Resilience and spend: operating limits, budgets and circuit breakers

What the gateway does when an upstream fails or spend has to be held, how to set it up,
and what to do when something looks wrong. The design is in ADRs
[0023](../adr/0023-attempts-retries-and-fallback.md) (attempts),
[0024](../adr/0024-coordination-in-redis.md) (Redis) and
[0025](../adr/0025-budgets-and-metering-in-postgresql.md) (budgets and metering).

## Setting it up

| What | Where | Who |
|---|---|---|
| Retries and fallback | The routing policy's `reliability` section: `max_total_attempts`, `retry_transient_statuses`, `fallback_before_first_byte`, and `constraints.deadline_ms` ([routing policies](routing-policies.md)) | `policies.publish` |
| Key limits | Console, **API keys**, "Save limits" on a key; or `PUT /projects/{id}/keys/{key_id}/limits` | `limits.manage` (owner, admin) |
| Deployment capacity | Console, a deployment's **Capacity** fields; or `max_concurrency` and `rate_limit_rpm` on the deployment | `deployments.manage` |
| Budgets | Console, **Budgets**; or `/projects/{id}/budgets` | `budgets.manage` (owner, admin) |
| Circuit thresholds and timeouts | Gateway environment: `CIRCUIT_*`, `REDIS_*`, `RETRY_BACKOFF_SECONDS`, `RESERVATION_GRACE_SECONDS` ([environment](environment.md#gateway)) | operator |

A fallback is only as useful as the pool: `tenax/auto` falls back through the eligible
deployments of the policy's `allowed_model_aliases`, in the order the router ranked
them. Put at least two deployments, ideally on different providers, in the pool. The
development stack's `failover` policy is an example (`mock-503`, then the Anthropic-style
`mock-claude-overloaded`, then `mock-claude`).

A hard budget refuses a request whose worst case does not fit: input estimate plus the
output-token bound (the request's `max_tokens`, else the policy's
`max_output_tokens_bound`) at the deployment's rate card. The provider is sent that same
bound as its limit, so an answer cannot run past what was reserved for its output. Clients
that send a realistic `max_tokens` waste less of a budget on headroom.

If answers stop early with `finish_reason: "length"` and the client sent no `max_tokens`,
raise the policy's `max_output_tokens_bound`. Reasoning models spend part of the limit on
hidden reasoning, so they need a higher one.

## Reading what happened

Every governed request has a row in `inference_requests` (its `id` is the routing
decision's id) and one row per attempt in `upstream_attempts`, with usage and cost
in `usage_observations` and `cost_observations`. None of them holds request or response
content. For one request, by the `x-tenax-request-id` a client saw:

```sql
SELECT r.status, r.error_code, r.attempt_count, r.served_alias, r.cost_usd, r.cost_uncertain,
       a.ordinal, a.kind, a.outcome, a.alias, a.response_status, a.error_type, a.usage_status
FROM inference_requests r LEFT JOIN upstream_attempts a ON a.request_id = r.id
WHERE r.request_id = 'req_...'
ORDER BY a.ordinal;
```

`kind` is `initial`, `retry` (the same deployment) or `fallback` (another one).
`outcome` `skipped` with an `error_type` such as `CIRCUIT_OPEN`, `CONCURRENCY_FULL`,
`RATE_CAP` or `BUDGET_INSUFFICIENT` means the deployment was passed over without a call.
`usage_status` `uncertain` means tokens may have been used but none were reported, and
the attempt was charged its upper bound. The console shows the same thing: **Decision
Explorer**, search by request id ([Insights](insights.md)).

## Runbook: Redis outage

**Symptom.** Governed requests answer `503 INTERNAL_ERROR` ("... temporarily
unavailable"), `/health/ready` is `503` with `"coordination": "failed"`, and the gateway
logs coordination errors.

**Why.** Rate limits, concurrency and circuits cannot be checked, and the gateway fails
closed rather than serving unlimited traffic (SPEC.md 8.4).

1. Check Redis: `docker compose ps redis`, `docker compose logs --tail 50 redis`, and
   from a gateway container that `REDIS_URL` resolves and answers.
2. Restore it. Nothing needs restoring from backup: Redis holds no spend, only counters,
   leases and circuit states, which rebuild themselves.
3. Readiness returns on its own within one check; no gateway restart is needed.

**Afterwards.** Counters and circuits start fresh, so for up to a minute keys may get a
little more than their per-minute limit, and a still-failing deployment is called until
its circuit opens again. Budgets are unaffected.

## Runbook: a deployment keeps being skipped (circuit open)

**Symptom.** Requests are served by a backup, or answer `503 UPSTREAM_UNAVAILABLE`
with `Retry-After`, and decisions show `CIRCUIT_OPEN` for the deployment.

1. Look at its recent attempts (`upstream_attempts` by `deployment_id`, newest first):
   `error_type` and `response_status` say whether it timed out, answered 5xx/429/529,
   or sent malformed responses.
2. Verify the provider account (console or `POST /providers/{id}/test`).
3. Nothing needs resetting: after `CIRCUIT_COOLDOWN_SECONDS` one probe call tests it, and
   a success closes the circuit. To take it out deliberately, disable the deployment.

A client's own bad request (a 4xx), a client disconnect or the gateway's own stream cap
never counts against a deployment.

## Runbook: budget reconciliation

**Symptom.** A budget's `reserved_usd` stays above zero with no traffic, or spend looks
higher than the provider's invoice.

- **Held amounts.** A reservation is released when its attempt ends. If a gateway
  instance died mid-request, or PostgreSQL stalled while an amount was being held or
  settled, the reservation is settled by any instance's reconciler once it passes
  `expires_at` (request deadline + longest stream + `RESERVATION_GRACE_SECONDS`), every
  `RECONCILE_INTERVAL_SECONDS`, charging the full reserved amount as uncertain. To see them:

  ```sql
  SELECT state, count(*), sum(reserved_usd), min(expires_at)
  FROM budget_reservations WHERE project_id = '...' GROUP BY state;
  ```

- **Uncertain spend.** `uncertain_usd` is the part of `spent_usd` charged at an upper
  bound because the provider reported no usage (timeouts after sending, interrupted or
  cancelled streams, deployments without stream usage). It is deliberately an
  over-estimate; declare `stream_usage` on deployments that report it, and ask clients
  to send `stream_options.include_usage`.
- **Never edit `budget_periods` by hand while gateways are running**; they update it with
  conditional statements. To start a period over, delete the budget and create it again
  (it then counts the cost already recorded in the period).

## Runbook: clients get `429`

- `RATE_LIMITED` (retryable, `Retry-After`): the key's own limit. Raise it, or spread the
  traffic over keys if that is intended.
- `BUDGET_EXCEEDED` (not retryable): a hard budget of the project has not enough left for
  the request's worst case. Look at the budget in the console; raise it, switch it to
  `soft`, or wait for the period to reset (00:00 UTC).
