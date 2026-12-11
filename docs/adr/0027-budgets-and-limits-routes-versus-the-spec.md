# ADR 0027: Budgets, key limits and capacity: where they differ from SPEC.md

- Status: Accepted
- Date: 2026-12-11

## Context

SPEC.md 11.1 lists `GET/POST /api/v1/budgets` and `GET /api/v1/usage-metering`; section 12
lists a `limits` column on `virtual_api_keys` and a `rate_limit_config` table, and sketches
budget reservations in Redis (12.3). AGENTS.md forbids editing the spec, so the
differences are recorded here for the owner.

## Decisions

| SPEC.md | Built | Why |
|---|---|---|
| `GET/POST /api/v1/budgets` | `GET/POST /api/v1/projects/{project_id}/budgets`, `PATCH`/`DELETE .../budgets/{budget_id}` | A budget belongs to a project; the project in the path is the authorization anchor, as for keys and policies (ADR 0022). Changing and removing a budget are needed to manage one |
| `virtual_api_keys.limits` (one field) | Three nullable columns: `rate_limit_rpm`, `rate_limit_tpm`, `max_concurrent_requests`; `PUT /api/v1/projects/{project_id}/keys/{key_id}/limits` | Typed, checked columns the gateway reads with the key on every request; a rotation copies them |
| `rate_limit_config` table | None; limits live on the key and on the deployment (`max_concurrency`, `rate_limit_rpm`) | Nothing else needs a limit yet. Redis keeps the live counters (ADR 0024) |
| Budget reservations in Redis, reconciled to PostgreSQL | Reservations in PostgreSQL (ADR 0025) | One consistency point; a Redis outage cannot lose or invent spend |
| `GET /api/v1/usage-metering` | Not present | Reading usage is Insights, Phase 5. The tables are filled from Phase 4; the budget list shows the current period's spend |
| Org- and key-level budgets (14.2) | Project budgets only | The phase's scope is project budgets; the ledger allocates per budget, so more scopes add rows, not a redesign |

New permissions: `budgets.read` (owner, admin, engineer, analyst), `budgets.manage` and
`limits.manage` (owner, admin). An engineer can create keys but cannot loosen or set their
limits, matching "cannot loosen security policy". Every change writes an audit event
(`budget.created`, `budget.updated`, `budget.deleted`, `key.limits_updated`,
`deployment.updated` with the changed capacity fields).

## Consequences

- A client written against 11.1 verbatim must use the project-scoped budget paths.
- If the owner wants sections 11 and 12 to describe what exists, the table above is the
  diff.
