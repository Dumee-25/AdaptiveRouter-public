# ADR 0041: No stored policy drafts for the pilot

- Status: Accepted
- Date: 2026-12-12

## Context

SPEC.md 2.1 lists "versioned policies with draft/validation/publish/rollback", 10.3 lists
`PATCH /api/v1/policies/{policy_id}/draft`, and 13.1 says an Engineer can "create
drafts". ADR 0015 chose not to materialise `DRAFT` and `RETIRED`: a document is validated
(`POST .../policies/validate`, which stores nothing) and then published as an immutable
version, and what serves changes only when an administrator moves the active pointer.
ADR 0022 recorded the missing route. The Phase 7 brief asks to check this MVP gap.

## Decision

Stored drafts stay out of the pilot. The lifecycle the pilot has:

| SPEC.md step | What Tenax does |
|---|---|
| Draft | The console's policy form (or a JSON file for `app.policy_cli`) holds the work in progress; nothing is stored until it is published |
| Validate | `POST /api/v1/projects/{id}/policies/validate`: the schema, the catalog references and the hard constraints, with warnings, storing nothing; Engineers may call it |
| Publish | `POST /api/v1/projects/{id}/policies`: an immutable, hashed version, audited; it does **not** serve yet |
| Activate | `POST .../policies/{name}/versions/{version}/activate`: the pointer moves, audited; this is the step that changes traffic |
| Rollback | `POST .../policies/{name}/rollback` (the version before the active one) or activating any earlier version, audited; see `docs/operations/runbooks.md` |

Why this is enough for a pilot:

- **The safety property is already there.** A published version that has not been
  activated changes nothing, so it already plays the part of a reviewed draft, and it is
  immutable, which a draft is not. Rollback is one audited pointer move.
- **What is missing is convenience**: an Engineer cannot save unfinished work on the
  server, and a published version that was never activated stays in the list (versions
  are never deleted, so decisions can always be explained).
- A stored draft needs a table, a permission boundary (who may edit whose draft), a
  console editor that saves as you go and conflict handling. None of that changes what a
  pilot can safely do, and the schema leaves room for it (ADR 0015).

## Consequences

- SPEC.md 20 "versioned policies with draft/validation/publish/rollback" is **partly met**:
  validation, publish and rollback are real; drafts are client-side only.
- An Engineer can validate a document and hand it to an administrator to publish; the
  role cannot publish or activate (SPEC.md 13.1, "cannot loosen security policy").
- Revisit when a pilot organization asks for shared drafts or for review before publish.
