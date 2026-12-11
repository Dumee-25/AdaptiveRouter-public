# ADR 0029: Insights routes and gaps: where they differ from SPEC.md

- Status: Accepted
- Date: 2026-12-11

## Context

SPEC.md 11.1 lists the Insights endpoints without an organization or project in the path,
section 16.1 lists Prometheus metrics, and section 19 lists what Phase 5 delivers. AGENTS.md
forbids editing the spec, so the differences, and what this phase leaves to later ones,
are recorded here for the owner.

## Routes

| SPEC.md 11.1 | Built | Why |
|---|---|---|
| `GET /api/v1/insights/overview` | `GET /api/v1/organizations/{org_id}/insights/overview` | The organization in the path is the authorization anchor (ADR 0022): the views aggregate across projects, so they cannot be anchored on one. `project_id` narrows to one project of that organization |
| `GET /api/v1/insights/usage` | `GET /api/v1/organizations/{org_id}/insights/usage?group_by=` | As above. `group_by` is `project`, `model` (the deployment called), `provider`, `task_class`, `key` or `day`; one endpoint covers "cost by project/model" |
| `GET /api/v1/insights/latency` | `GET /api/v1/organizations/{org_id}/insights/latency` | As above. Errors are in the same view (per-deployment failures and skips, and requests that did not succeed by code) rather than a separate errors endpoint |
| `GET /api/v1/requests` | `GET /api/v1/organizations/{org_id}/requests` | A list needs an anchor; a single request does not (below) |
| `GET /api/v1/requests/{request_id}` | As specified | `request_id` is the gateway's `req_...` id, the one a client sees in `x-tenax-request-id`. The organization comes from the request; a request of another organization is `404` |
| `GET /api/v1/requests/{request_id}/attempts` | As specified | |
| `GET /api/v1/requests/{request_id}/decision` | As specified | `recorded: false` when the decision was dropped under load (ADR 0016) |
| (none) | `GET /api/v1/projects/{project_id}/insights/observe-mode` | The served-versus-shadow comparison section 19 asks for. Shadow policies are per project, so the project is the anchor |

## Gaps left for later phases

- **Prometheus metrics (16.1) are not built.** Section 19 does not place them in a phase,
  and Phase 5's deliverables are the dashboard on persisted data. Metrics are operational
  telemetry with different guarantees (sampling, scrape intervals, label cardinality); the
  owner may want them with the Phase 7 hardening and runbooks.
- **No rollup tables.** Every view reads the ledger at request time (ADR 0028). Section 12's
  `deployment_rollups` and the telemetry rollup worker of section 17 are not built: at pilot
  volume the exact answer from the rows is fast enough, and section 12 itself says to roll
  up "as scale requires". When it does, rollups are derived from the same rows.
- **Requests refused before routing are not in Insights**: an invalid or revoked key, a
  malformed body, a key's own rate or concurrency limit, routing state that cannot be read.
  The gateway opens the request's ledger row after the routing decision; those refusals are
  in its logs only. Recording them would need a new, content-free table, written on the
  request path.
- **A decision without a request row is not shown.** If the ledger cannot be written the
  request is refused with `503` (fail closed, ADR 0025), but its decision may already be
  queued. Such decisions are not listed, because Insights lists requests.
- **Expired reservations.** The cost of a reservation that expired before settling is
  charged to the budget (ADR 0025) but has no cost record on an attempt; Insights counts
  expired reservations as an alert, not as spend by deployment.
- **Observe-mode estimates are sampled.** Counts and agreement are over every shadow
  decision; the estimated cost and latency difference reads the newest 1,000 pairs (said in
  the response). The served route's estimate is the serving policy's prediction at
  decision time, from the stored explanation.
- **Notification.** Alerts are shown in the console; nothing is sent (e-mail, webhooks).
- **Exports** (CSV/JSON) are Lab's reports (section 15, Phase 6).

## Consequences

- A client written against 11.1 verbatim must use the organization-scoped list and
  overview paths; the per-request paths are as specified.
- If the owner wants sections 11, 16 and 19 to describe what exists, the tables above are
  the diff.
