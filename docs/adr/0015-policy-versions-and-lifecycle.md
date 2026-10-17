# ADR 0015: Policy documents, immutable versions and their lifecycle

- Status: Accepted
- Date: 2026-10-12

## Context

SPEC.md section 9.1 describes `DRAFT -> VALIDATED -> PUBLISHED -> RETIRED` with
immutable published versions, where rollback means re-activating an earlier
version and every such move is auditable. Section 12.2 says to "never rewrite
past decision snapshots". There is no management API until Phase 3, so Phase 2
needs a way to do all of this that is not an HTTP surface without authentication.

## Decision

- **A policy is a JSON document**, validated by the shared package (shape and
  semantics) and, when the catalog and evidence are known, against them: aliases
  exist, a provider allowlist matches something in the pool, a quality gate's
  evaluation set exists in the project for that task class with a deterministic
  scoring method. A gate nothing currently passes is a *warning*, not an error.
- **A published version is a row that is never updated or deleted.** A
  PostgreSQL trigger rejects `UPDATE` and `DELETE` on `routing_policy_versions`,
  so immutability is not a convention of the application. Each row stores the
  canonical JSON and its SHA-256, the publisher and the time.
- **Publishing is idempotent by content.** Re-publishing a document equal to the
  latest version (compared by hash of the canonical form, so key order is
  irrelevant) adds nothing, which makes seeds and scripts safe to re-run.
- **Publishing never serves.** What serves is a pointer: a policy's
  `active_version_id`, the project's `default_policy_id`, and the project's
  `shadow_policy_version_id`. Activating, rolling back and moving the pointers
  change a pointer and write an `audit_events` row, in one transaction.
  Rollback is "activate the version before the active one".
- **A request keeps the version it started under.** The gateway reads the
  pointers per request and holds the resolved version for the whole request,
  whatever is activated meanwhile.
- **Operated from a terminal for now.** `python -m app.policy_cli` (list,
  validate, publish, activate, rollback, default, shadow) runs inside the
  control-api image. It is not an endpoint, because an endpoint without
  authentication and roles would be a hole; Phase 3 adds the management API on
  the same functions.
  *Done in Phase 3:* `app/policies.py` now sits behind authenticated, role-checked
  endpoints under `/api/v1/projects/{id}/policies` and the console
  ([ADR 0018](0018-identity-sessions-and-roles.md),
  [ADR 0021](0021-web-console-server-side-only.md)). The CLI remains as an operator
  tool and writes the same audit events.
- **The seed never overrides an operator.** It publishes its documents, and
  activates one only when the policy has no active version. A pointer that has
  ever been set or cleared is left alone, which the audit log can tell apart
  from one that was never set. A seed document that changes is published as a new
  version and reported as "not activated".

## Consequences

- `DRAFT` and `RETIRED` are not materialised: a document is validated and
  published in one step, and retiring is not deleting. Phase 3's console follows
  that: **Check** validates without storing anything, then the document is
  published. Stored drafts and retirement would sit on top of this without a
  schema change.
- Because the document is the unit, a policy edit is a new version with a new
  hash; two policies that differ only in a comment cannot exist (the JSON has
  no comments).
- Every tenant-owned row carries `org_id` and `project_id` and every query is
  scoped by them, with composite foreign keys so a version cannot point at a
  policy of another project. Phase 3 added tenants without a rewrite, as intended.
- The PostgreSQL trigger is not part of SQLite (tests); the Compose smoke test
  proves it against the real database.
