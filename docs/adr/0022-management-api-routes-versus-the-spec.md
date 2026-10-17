# ADR 0022: Management API routes: where they differ from SPEC.md section 11.1

- Status: Accepted
- Date: 2026-10-17

## Context

SPEC.md 11.1 lists the MVP management routes, and 11.2 says the tenant is "chosen by
authenticated membership, never an arbitrary unverified `organization_id` field" and to
"add only routes backed by working service/database implementation". Building Phase 3
against both produced a few routes that are shaped differently from the list. AGENTS.md
forbids editing the spec, so the differences are recorded here and in the Phase 3 report
for the owner to decide whether 11.1 should change. The checked-in OpenAPI document
(`packages/schemas/openapi/control-api.openapi.json`) is the contract as built.

## Decisions

| SPEC.md 11.1 | Built | Why |
|---|---|---|
| `GET/POST /policies`, `GET /policies/{policy_id}`, `.../versions`, `.../validate`, `.../publish`, `.../activate-version` | `/projects/{project_id}/policies` (list, publish), `.../policies/{name}` (one policy and its versions), `.../policies/{name}/versions/{n}` (a document), `.../policies/validate`, `.../versions/{n}/activate`, `.../policies/{name}/rollback`, `PUT .../default-policy`, `PUT`/`DELETE .../shadow-policy` | A policy belongs to a project, so the project in the path is the authorization anchor (the caller's membership of its organization), and a name is unique within it. Versions are immutable rows; "activate" and "rollback" move a pointer ([ADR 0015](0015-policy-versions-and-lifecycle.md)). Default and observe-mode pointers are routes of their own because the spec's flows need them |
| `PATCH /policies/{policy_id}/draft` | None | There are no stored drafts (ADR 0015). `validate` checks a document without storing it, and publishing is the step that stores it |
| `POST /projects/{id}/keys/{key_id}/revoke` | `DELETE /projects/{id}/keys/{key_id}`, and `POST .../keys/{key_id}/rotate` | Revoking is the delete of a usable key; the row stays with status `revoked` so the list shows what happened. SPEC.md 10.4 asks for rotate as well |
| `GET /audit-events` | `GET /organizations/{org_id}/audit-events` (filters `project_id`, `event_prefix`) | The organization comes from the path and is checked against membership instead of being a query filter a caller could vary |
| (not listed) | `/auth/signup`, `/auth/login`, `/auth/logout`; members of an organization; `GET`/`PATCH`/`DELETE` of providers and deployments; project aliases | Sign-in and the team are needed to use the API at all, and the catalog needs reading, renaming, disabling and deleting (ADR 0019) |
| `/insights/*`, `/requests/*`, `/budgets`, `/lab/*`, `/usage-metering` | Not present | Later phases (4 to 6). No route returns a placeholder |

## Consequences

- A client written against section 11.1 verbatim works for the current user,
  organizations, projects, providers and deployments, but not for policies, key
  revocation or the audit log without adjusting paths.
- Because every project-scoped route derives the organization from the project, there is
  no `organization_id` in any policy, key or alias body.
- If the owner wants 11.1 to describe what exists, the table above is the diff.
