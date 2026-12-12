# ADR 0039: Retention of request metadata

- Status: Accepted
- Date: 2026-12-12

## Context

Tenax stores no prompt or response by default (SPEC.md 13.3), but it stores metadata
about every request: the ledger row, its routing decision, attempts, usage and cost, budget
holds, and shadow decisions. SPEC.md 12 asks for short raw-trace retention defined apart
from aggregate retention, 13.3 for retention controls, and 19 for "documented retention
controls". Until Phase 7 nothing was ever deleted.

## Decision

- **One command, run on a schedule.** `python -m app.retention` deletes what is past its
  window. It is a dry run unless given `--apply`; both print how many rows of each table
  they would delete, or did. It runs in the control API image (the gateway's database role
  cannot delete). Staging runs it daily from a scheduled job (see
  `docs/operations/retention.md`).
- **Windows, all settings with floors:**
  | What | Setting | Default | Floor |
  |---|---|---|---|
  | Request traces: ledger, decisions, attempts, usage, cost, budget holds, shadow decisions | `RETENTION_TRACE_DAYS` | 90 | 35 |
  | Ended sessions (signed out, revoked, expired) | `RETENTION_SESSION_DAYS` | 30 | 1 |
  | Sign-in throttle windows | (their own windows) | an hour at most | |
  | Audit events | `RETENTION_AUDIT_DAYS` | kept for ever | 365 |
- **A trace goes whole.** A request and everything that hangs off it are deleted in one
  transaction, children first, in batches of `--batch-size` requests (1000) so the
  ledger the gateway writes to is never locked for long. A request still in progress is
  never deleted.
- **Spend is never freed.** Budget periods (the running totals a budget is enforced
  against) are not deleted with the cost rows they summarize, and the trace floor (35
  days) is longer than the longest budget period (a month), so a period can always be
  rebuilt from its own rows while it is current.
- **The audit log is not trimmed by default.** It is the record of who changed what; a
  deployment that must delete it sets `RETENTION_AUDIT_DAYS` (a year at least).
- **Every deletion is accounted for.** An applied run records `retention.applied` in the
  audit log of each organization whose traces it deleted, with the count and the cutoff.
- **What is not covered.** Evaluation sets are content a tenant uploads on purpose; they
  stay until the tenant replaces or purges them (ADR 0031). Lab runs and results keep
  their numbers; a link from a result to a deleted trace stops resolving. Backups hold
  deleted rows until they expire themselves (`docs/operations/backups.md`).

## Consequences

- Insights can show at most `RETENTION_TRACE_DAYS` of history. There are no rollups yet
  (ADR 0029), so longer trends are lost with the raw rows; that is a pilot limitation.
- Per-organization windows (a tenant asking for 30 days) are not supported; the window is
  the deployment's. Deleting one organization's data on request is a runbook procedure,
  not a product feature.
- Partitioning the ledger (SPEC.md 12) is not done; batched deletes are adequate at pilot
  volume and are what the load test measures.
