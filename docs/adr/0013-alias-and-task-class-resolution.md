# ADR 0013: Model alias and task class resolution

- Status: Accepted
- Date: 2026-10-12

## Context

SPEC.md section 5.4 says `tenax/<task-class>` declares the class and an unknown
class returns `UNKNOWN_MODEL_ALIAS`, and that the `x-tenax-task-class` header is
validated against a whitelist. Section 18.1 lists a release-blocking test that
an "unknown task class falls back to `general` only as documented", but nothing
documents a fallback case.

## Decision

An unknown task class is **always rejected, never treated as `general`.**

| Input | Result |
|---|---|
| `model: "tenax/auto"` | class `general`, or the header's class |
| `model: "tenax/<class>"`, class on the project's whitelist | that class |
| `model: "tenax/<class>"`, not on the whitelist (or `tenax/`, `tenax/AUTO`) | `404 UNKNOWN_MODEL_ALIAS` |
| `x-tenax-task-class` that is not on the whitelist, or malformed | `400 INVALID_REQUEST`; the value is not echoed |
| header and model-name class both present and different | `400 INVALID_REQUEST` |
| explicit alias from the catalog | that alias' deployment; class `general` or the header's |
| anything else | `404 UNKNOWN_MODEL_ALIAS` |

- `general` is always valid even if a project does not list it, because it is the
  default class. `auto` is reserved and cannot be a class name.
- Catalog aliases are lowercase, `[a-z0-9._-]`, with no slash, so one can never
  collide with the `tenax/` namespace.

## Consequences

- A typo in a class is an error the caller sees, rather than traffic silently
  landing in the wrong class and being measured against the wrong baseline.
- If the owner prefers a fallback for the header form, it is one branch in
  `app/request_validation/aliases.py` and should be documented before it is added.
