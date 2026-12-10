# ADR 0018: Management-plane identity, sessions and roles

- Status: Accepted
- Date: 2026-10-17

## Context

Phase 3 puts a management API in front of the data that Phases 1 and 2 only
seeded: providers, deployments, keys and policies of more than one organization.
SPEC.md 11.2 asks for secure cookie sessions with CSRF protection for
cookie-authenticated changes, 13.1 defines five roles and says every permission is
enforced on the server, and 13.4 names cross-tenant ID enumeration as a threat.

## Decision

**People, not API keys.** A person has an account (e-mail and password) and a role
*per organization*, so someone can own one organization and view another. A gateway
virtual key can invoke inference and nothing else; the control API accepts only a
session cookie, so a key cannot reach it at all (SPEC.md 13.1).

**Passwords** are hashed with argon2id (the library's low-memory profile: 3
passes, 64 MiB, 4 lanes; tests lower the cost). The minimum length is 12. After
`LOGIN_MAX_FAILURES` (10) consecutive failures an account refuses sign-in for
`LOGIN_LOCK_SECONDS` (15 minutes), and the lock is audited as `auth.locked`. A wrong
password, an unknown e-mail and a disabled account all give the same `401` after
the same amount of work. A locked account answers `429` with `Retry-After`, which
does confirm that the account exists; that is accepted so a legitimate person is
told why they cannot sign in.

**Sessions are server-side.** Signing in creates a random 256-bit token, sent in the
`tenax_session` cookie (`HttpOnly`, `SameSite=Lax`, `Secure` everywhere but
development). Only its SHA-256 is stored, so a database leak does not leak usable
sessions. A session lives `SESSION_TTL_SECONDS` (12 hours), can be revoked
(sign-out), and stops working when its account is disabled. Sign-up is open by
default in development only (`SIGNUP_ENABLED` overrides it).

**CSRF without storing a second secret.** For cookie-authenticated changes
(anything but GET, HEAD and OPTIONS) the request must carry `x-csrf-token`, an HMAC
of the session token. A page that cannot read the `HttpOnly` cookie cannot produce
it. If the request has an `Origin` header it must also be one of `WEB_ORIGINS`;
the web server relays the browser's. Both checks happen before the handler runs.

**Roles and permissions** are a table in `app/identity/rbac.py`, and `GET /me`
returns each membership's permissions so the console can offer only what is
allowed. The API still decides every request.

| Role | May |
|---|---|
| owner | everything, including the organization itself |
| admin | everything except the organization; manages only engineers, analysts and viewers |
| engineer | read; create keys; validate policies. Cannot change providers, publish policies or revoke keys |
| analyst | read projects, deployments and policies |
| viewer | read the organization, projects and deployments |

**Tenant isolation is derived from the resource.** The organization of a request is
the one that owns the resource it names, checked against the caller's memberships;
an organization id in a body is never trusted on its own. Not being a member is
`404 NOT_FOUND`, the same answer as a resource that does not exist, so ids cannot
be probed across tenants. `403 FORBIDDEN` is reserved for members who lack a
permission. Every tenant-owned query is scoped by `org_id`, and composite foreign
keys make it impossible for a row to point at another organization's parent.

**Everything that matters is audited** in `audit_events`, with who did it and to
what, holding identifiers and versions and never secrets or content: `provider.*`,
`deployment.*`, `alias.*`, `key.created|rotated|revoked`, `policy.*`, `member.*`,
`project.created`, `organization.created` and `auth.locked`. Owners and
administrators read it through `GET /organizations/{id}/audit-events` (paginated).

## Consequences

- There are no invitations. An administrator adds an *existing* account to an
  organization, so in a hosted environment sign-up has to be enabled while the
  first accounts are made. E-mail invitations need an e-mail channel that does not
  exist yet.
- No SSO or OIDC; SPEC.md 11.2 allows "audited OIDC integration" as an alternative
  to cookies, and this is the cookie path.
- Account lockout is per account and stored in the database, which is enough to
  slow guessing a password but is not a rate limiter. Per-IP limits arrive with
  Phase 4's rate limiting.
- Login and password endpoints are not CAPTCHA-protected and there is no password
  reset or e-mail verification, for the same reason as invitations.
- Roles are per organization, not per project. Project-scoped roles are not
  required by the spec's table.
