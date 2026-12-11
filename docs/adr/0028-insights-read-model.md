# ADR 0028: Insights reads the gateway's ledger directly

- Status: Accepted
- Date: 2026-12-11

## Context

Phase 5 (SPEC.md section 19) asks for request history, cost by project and model, latency
and error charts, traces with the attempt waterfall, fallback counts, policy explanations
with the decision margin, the observe-mode comparison, near-real-time refresh, alerts and
empty states. It is done when every displayed KPI traces back to persisted events with
accuracy and provenance labels, and nothing is fabricated.

From Phase 4 the gateway writes, on the request path, one `inference_requests` row per
governed request (its `id` is the routing decision's `rt_...` id), an `upstream_attempts`
row per attempt (skipped ones too, with the reason), and per sent attempt a
`usage_observations` row (`reported` or `upper_bound`) and a `cost_observations` row
(`calculated_from_reported_usage`, or `reservation_upper_bound` with `uncertain = true`).
Routing and shadow decisions are written off the response path and may be dropped under
load (ADR 0016). No content is stored anywhere.

## Decisions

**Read the ledger, add no copy of it.** The control API answers every Insights question
with SQL over those tables at read time (`app/insights/`). There are no rollup tables, no
materialized views and no second store, so a number on a page is the rows, and a
correction to a row (there are none today: the ledger is append-and-settle) would show at
once. One migration (`0008`) adds an index on `inference_requests (org_id, started_at)`,
the predicate every view starts from. If volume ever needs rollups, they will be derived
from these rows and labelled with their refresh time; they are not needed for a pilot.

**One window basis.** A window is `[since, until)` in UTC, at most 31 days, 24 hours by
default. Requests are placed by `started_at`, and a request's attempts, usage and cost
count with it, so a request that crosses a boundary is never split. Observe mode places
shadow decisions by their `created_at`. Every response states its window and basis.

**Provenance is part of the shape.** Spend is always reported as `calculated_usd` (reported
usage priced with the deployment's rate card, the rate card version kept on each cost
record) plus `upper_bound_usd` (charged because no usage was reported; the true cost is at
most this) and their sum, with counts of each. The console prefixes any total that
includes an upper bound with "≤" and calls it uncertain wherever it appears. Tokens are
split the same way. Latency is `measured` (by the gateway). Observe-mode cost and latency
comparisons are `estimated` (the router's predictions for both routes, never executed) and
carry a methodology string that says they are not measured savings. A call with usage but
no rate card is counted as unpriced, never as zero.

**Exact percentiles.** p50 and p95 are nearest-rank over every row in the window
(`row_number()` and `count()` window functions; rank `ceil(p * n / 100)` in integer
arithmetic, so PostgreSQL and the SQLite tests agree). Nothing is sampled or interpolated,
and the smoke test checks the answer against PostgreSQL's `percentile_disc`. Request
duration is over succeeded requests; first byte is over sent attempts.

**Dropped decisions are shown, not hidden.** A request whose decision was not recorded
still appears with its attempts; its trace says the decision was not recorded and why that
can happen. The overview reports decision coverage (requests older than 60 seconds, so
the recorder has had time, and how many have a decision) and raises
`DECISIONS_NOT_RECORDED` when some are missing.

**Alerts are derived, not stored.** The overview's alerts are computed from the same rows
when read: a hard budget exhausted or past its alert threshold (from the budget's current
period, as the budget list computes it), uncertain spend in the window, expired
reservations, targets skipped because a circuit was open, decisions not recorded, and
requests still in progress after an hour. Nothing is sent anywhere; notification is not in
this phase.

**Three permissions, by what a role should see.** `insights.read` (traffic, latency,
errors, observe-mode agreement), `spend.read` (cost, tokens, cost estimates, reservations)
and `traces.read` (per-request history and traces):

| | owner | admin | engineer | analyst | viewer |
|---|:-:|:-:|:-:|:-:|:-:|
| `insights.read` | ✓ | ✓ | ✓ | ✓ | ✓ |
| `spend.read`, `traces.read` | ✓ | ✓ | ✓ | ✓ | |

A viewer sees aggregate traffic but not money or individual requests. Spend is omitted
(`null`) from views a caller without `spend.read` may otherwise read, rather than
refusing the whole view. Which key made a request is shown only with `keys.read`, and
filtering or grouping by key needs it.

**Tenancy.** Every view derives the organization from the path (or from the request or
project it names) and checks membership as every other route does: a non-member gets
`404`. A `project_id` filter must name a project of that organization, else `404`. Every
query is filtered by `org_id` before anything else, and names (projects, deployments, keys,
policies) are looked up within the organization, so a row can never be labelled with
another tenant's name.

**The console renders charts on the server.** Charts are inline SVG and HTML built by the
web server from the API's answers (ADR 0021: the browser calls no backend). Each chart has
a table of the same numbers, a legend, and states that are text and symbol, never colour
alone. "Real-time-ish" refresh is `router.refresh()` on an interval the reader can pause:
the page is rendered again on the server from fresh reads.

## Consequences

- Reads scale with the rows in the window. With the index, a 24-hour overview of a pilot's
  traffic is a handful of indexed scans; a 31-day window of heavy traffic will be slower,
  which is the point at which rollups should be added (see above).
- The numbers are exact and reproducible from SQL, which the smoke test does.
- A request refused before routing (a bad key, a malformed body, a key rate limit) has no
  ledger row, so it is not in Insights. The gateway's logs have it.
