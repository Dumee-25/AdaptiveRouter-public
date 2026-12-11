# ADR 0025: Budget reservations and metering in PostgreSQL, on the request path

- Status: Accepted
- Date: 2026-12-11

## Context

SPEC.md 14.2 asks for hard and soft project budgets per UTC day or month, an upper-bound
reservation before dispatch, settlement after, atomic admission across concurrent
requests, and reconciliation after crashes. SPEC.md 12.3 sketches the reservation in
Redis with PostgreSQL as the durable ledger reconciled from it. Section 20 expects a trace
for every request. Routing decisions are written off the response path through a bounded
queue that may drop records under load (ADR 0016); spend cannot be best-effort.

## Decision

**Reservations are made in PostgreSQL itself** (`app/metering/ledger.py`), not in Redis:

- `budget_accounts` holds a project's budget (at most one `daily` and one `monthly`, USD,
  `hard` or `soft`, an alert threshold). `budget_periods` holds one row of counters per
  budget and period (`spent_usd`, `uncertain_usd`, `reserved_usd`), created on first use
  from the cost already recorded for the project since the period began.
- Before each attempt, its upper bound (input estimate plus the output-token bound of
  SPEC.md 7.4, at the deployment's rate card) is reserved against **every** budget of the
  project in one transaction: the budgets are locked in id order, a hard budget is
  charged only by a conditional `UPDATE ... WHERE spent + reserved + amount <= limit`, and
  if any hard budget has no room the whole reservation rolls back. A soft budget is
  charged unconditionally and never refuses. The reservation row
  (`budget_reservations`) records how much went to each budget.
- When the attempt ends it is settled once, by a conditional state change
  (`reserved` to `settled`): the reservation is released and the actual cost is added to
  `spent_usd`. A reservation whose gateway died is found by its `expires_at` (the
  request deadline plus the longest stream plus `RESERVATION_GRACE_SECONDS`) and settled
  by each instance's reconciler every `RECONCILE_INTERVAL_SECONDS`, charging the full
  reserved amount as uncertain. A late settlement after expiry changes nothing.
- The router also sees the tightest hard budget's remaining amount in its snapshot, and
  rules out candidates whose cost upper bound does not fit (`BUDGET_INSUFFICIENT`). The
  reservation is still what decides: concurrent requests can all see room that only
  some of them get.

**Metering is written on the request path**, in the same database: the request row
(`inference_requests`, whose id is the routing decision's id) before the first attempt,
then each attempt (`upstream_attempts`), its usage (`usage_observations`) and its cost
(`cost_observations`) as it ends, then the request's outcome. If the request row or a
reservation cannot be written the request is refused with a retryable `503` before any
upstream call: a governed request is never served unmetered. A failure to write a later
record is logged and does not fail a response that was already produced.

**Cost provenance.** Usage the provider reported is costed at the rate card
(`calculated_from_reported_usage`). When tokens may have been used but no usage was
reported (a timeout after the request was sent, an interrupted or cancelled stream, a
stream without usage), the attempt is charged its reserved upper bound and marked
uncertain (`gateway_upper_bound`), never zero. An attempt that cannot have used tokens (a
connection failure, an error status) records no cost. Budgets show how much of the spend
is such an upper bound.

## Consequences

- Admission costs one short transaction per attempt on the gateway's own database. A
  single PostgreSQL is the consistency point; there is nothing to reconcile from Redis,
  and a Redis outage never loses or invents spend (ADR 0024).
- Hard budgets are conservative: a request is refused when its worst case does not fit,
  even if it would in fact have cost less. That is SPEC.md 14.2's "when uncertain, deny".
- A budget created part-way through a period counts what the project already spent in it.
- Key- and organization-level budgets (also in SPEC.md 14.2) are not built; only project
  budgets are. Alerts are shown in the console; nothing is sent.
