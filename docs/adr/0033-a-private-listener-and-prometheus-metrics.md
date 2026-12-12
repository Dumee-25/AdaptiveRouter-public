# ADR 0033: A private listener for the gateway, and Prometheus metrics

- Status: Accepted
- Date: 2026-12-12

## Context

ADR 0020 put the gateway's control-plane routes (`/internal/v1/probe` for provider
verification, `/internal/v1/lab/...` for Tenax Lab) on its public port, protected by a
bearer token shared with the control API. A leaked token, or a bug in its check, would
then be reachable from anywhere the public port is. SPEC.md 16.1 asks for Prometheus
metrics and 16.4 for an "internal metrics endpoint, protected by network/auth controls";
ADR 0029 deferred both to Phase 7.

## Decision

**Two listeners, one process.** `python -m app.serve` binds the public port (`PORT`,
8080) and, when `INTERNAL_PORT` is set (9090 in Compose and staging), a second socket for
the same application. A middleware (`app/listeners.py`) decides by the socket a request
arrived on:

- `/internal/...` and `/metrics` are answered only on the internal port; on the public
  port they get the same `404 INVALID_REQUEST` as a path that does not exist, so a
  scanner learns nothing.
- The internal port serves only those paths and `/health/*`; `/v1/...` is refused there.
- With no internal port configured, `/internal/...` keeps working on the single port
  (tests and the previous deployments), but `/metrics` is not served at all, so metrics
  are never public by omission.

The internal port is published nowhere: in Compose and staging it is reachable only on
the private network, by the control API, the Lab worker and the console's server. The
bearer token is still required; the listener split is a second, independent control.
Interactive API docs (`/docs`, `/redoc`) are served only in development.

**Metrics.** `GET /metrics` on the internal port, in the Prometheus text format
(`prometheus-client`, a registry per application, no `_created` series). The names follow
SPEC.md 16.1:

| Metric | Labels |
|---|---|
| `tenax_requests_total` | `status` (outcome), `strategy`, `task_class` |
| `tenax_requests_refused_total` | `code` (error code), for refusals before routing |
| `tenax_gateway_routing_seconds` | |
| `tenax_gateway_overhead_seconds` | `stream` |
| `tenax_upstream_attempts_total` | `provider`, `error_class` |
| `tenax_upstream_first_token_seconds`, `tenax_upstream_duration_seconds` | `provider` |
| `tenax_stream_interruptions_total` | `provider` |
| `tenax_fallbacks_total` | `reason` |
| `tenax_provider_circuit_state` | `deployment_id` (0 closed, 1 open, 2 half open) |
| `tenax_budget_rejections_total` | `scope` (`project`, `request`) |
| `tenax_rate_limit_rejections_total` | `scope` (`key`, `deployment`) |
| `tenax_estimated_upstream_cost_total`, `tenax_calculated_upstream_cost_total` | `currency` |
| `tenax_telemetry_events_dropped_total` | |

Spec 16.1's `route_policy` label is `strategy` here: a policy *name* is chosen by a
tenant, so it would be unbounded and would leak a tenant's naming into a shared system.
Every label has a closed vocabulary: task classes outside the built-in five are `other`,
provider labels come from a fixed list of vendors, codes are normalized and length
bounded. No organization, project, key, request id, policy name or alias is ever a label.
`deployment_id` is an opaque UUID chosen by Tenax, bounded by the size of the catalog;
it is the one label that grows with tenants, as the spec asks.

**Overhead** is measured as the time from the request's arrival to the response's
first byte (or the stream's first chunk), minus the upstream's time to first byte, for
requests served on their first attempt (a retry's backoff is neither the gateway's time
nor the upstream's).

**Graceful shutdown.** `app.serve` gives Uvicorn `SHUTDOWN_GRACE_SECONDS` (20) to finish
requests in progress after `SIGTERM`; Compose allows 30 seconds before killing.

## Consequences

- Anything that calls the gateway's control plane (the control API, the Lab worker, the
  console's health card) must use the internal port: `GATEWAY_INTERNAL_URL` is
  `http://gateway:9090` everywhere.
- A Prometheus server scrapes `gateway:9090/metrics` from inside the network; there is no
  authentication on the endpoint beyond being unreachable from outside. The pilot runbook
  says so.
- Tracing (SPEC.md 16.2, OpenTelemetry) is not implemented; logs carry the request id, and
  the ledger and decision rows are the per-request record.
