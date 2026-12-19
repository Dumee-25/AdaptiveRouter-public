# ADR 0034: The routing decision is recorded with the request

- Status: Accepted
- Date: 2026-12-12

## Context

ADR 0016 recorded routing decisions off the response path, through a bounded queue that
drops items under load rather than slow a request. Phase 4 added the request ledger
(`inference_requests`), written synchronously at admission because spend must never go
unrecorded (ADR 0025). The two were separate: under load a request could have a ledger
row but no decision, so the Decision Explorer would show a request without its
explanation. The Phase 7 brief asks whether every request really has a trace when
decision records can be dropped.

## Decision

- The served decision is inserted **in the same transaction** as the request's ledger row
  (`Ledger.begin(start, decision)`), with the same id. If that transaction fails the
  request is refused with a retryable `503` before any upstream is called, as a ledger
  failure already was: a governed request is never served without its record.
- The queue keeps what may be lost without breaking a trace: shadow evaluations (observe
  mode), output-token observations (the estimator's input) and key last-used times. What
  it drops is counted in `tenax_telemetry_events_dropped_total`.
- Requests refused before routing (no or bad key, invalid body, unknown model alias) have
  no ledger row, by design: they are not governed and cost nothing. They are counted by
  error code in `tenax_requests_refused_total` and logged with their request id.

So the guarantee is: **every application request that passed authentication and routing
has a ledger row and its decision**, and every other request is in the metrics and the log.
Tenax Lab's own calls (ledger `origin = 'lab'`) are routed by the Lab run that makes them;
their decision is stored with that run and its digest (ADR 0030), not in
`routing_decisions`, and playground calls name a deployment with no policy at all.

## Consequences

- One more row per request is written synchronously. The insert is small and in a
  transaction the gateway already waited for; the load test measures the overhead with it
  (`docs/operations/load-tests.md`).
- The gateway's database role needs `INSERT` on `routing_decisions` (ADR 0032), which it
  had.
- Retention deletes a decision with its request (ADR 0039).
