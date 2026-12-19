# ADR 0036: Account security without an e-mail channel

- Status: Accepted
- Date: 2026-12-12

## Context

Phase 3 built sign-in with Argon2id hashes, an account lock after repeated failures,
`HttpOnly` sessions and CSRF tokens. It deferred per-address rate limiting of sign-in,
invitations, password reset and e-mail verification, because all of the last three need a
way to reach a person outside the product. SPEC.md 19 asks Phase 7 for "auth hardening";
the brief lists the deferred items.

Tenax has no e-mail sender, and adding one means choosing and paying for a provider,
handling bounces and deliverability, and a new place for secrets (a reset link is a
credential). The pilot is a small number of known organizations, each with an operator.

## Decision

**Built in Phase 7**

- **Per-address limits.** Failed sign-ins are counted per client address as well as per
  account: 30 failures from one address in 5 minutes refuse further attempts from it for
  the rest of the window, whatever accounts they name (`LOGIN_IP_*`), so spraying many
  accounts from one place is slowed even though each account is below its lock. Sign-ups
  are limited to 10 an hour per address (`SIGNUP_IP_*`). Both answer `429 RATE_LIMITED`
  with `Retry-After`. Counts are in PostgreSQL (`auth_throttles`, keyed by a SHA-256 of
  scope and address, never the address itself), updated with one atomic upsert, so they
  hold across control API replicas without Redis.
- **Whose address.** The control API is reached only through the console's web server, so
  its peer address is the web server's. The console relays the browser's address in
  `x-tenax-client-ip`, taken from the last `X-Forwarded-For` entry (the one the console's
  own reverse proxy appended), validated as an IP address. The control API believes the
  header only with `TRUST_CLIENT_IP_HEADER=true`, which is correct only where nothing but
  the console can reach it (Compose's internal network; staging publishes no control API
  port). IPv6 addresses count per /64, since one host commonly holds a whole /64.
- **Idle sessions end.** A session unused for `SESSION_IDLE_SECONDS` (2 hours) ends, as
  well as at its absolute expiry (12 hours).
- **Changing a password.** `POST /api/v1/auth/password` takes the current password and a
  new one, ends every other session of the person, and is audited in each of their
  organizations. A wrong current password counts as a failed sign-in, so a stolen session
  cannot guess its way to the password. The console has a "Your account" page for it.
- **An operator's account tool.** `python -m app.admin_cli` creates users, adds them to an
  organization, resets a password, disables, enables and unlocks an account, and ends all
  of a person's sessions. It reads passwords from a prompt or stdin, never an argument,
  and audits each change with the actor `cli:<operator>`. It is the replacement for the
  flows below, run by someone with database access.

**Not built, and why**

- **Invitations, password reset links, e-mail verification.** No e-mail channel; an
  operator uses the CLI instead. Adding a member who has an account is already in the
  product; a person without one is created by the operator, who hands over a one-time
  password out of band; the person should change it at once on the "Your account" page (nothing forces it).
- **Multi-factor authentication and SSO.** Not in the MVP list (SPEC.md 20); the pilot
  envelope says so.
- **Breached-password checks.** They need an outside service (or a large local list) and
  are left to the operator's policy.

## Consequences

- A pilot organization needs an operator to on-board people and to recover lost
  passwords. The onboarding guide and the accounts runbook say how.
- A deployment that puts something other than the console in front of the control API
  must leave `TRUST_CLIENT_IP_HEADER` off, or every request could claim any address.
- Development raises both per-address limits to 200, because all its traffic comes from
  one address and the smoke tests sign up many people; staging and production keep the
  defaults.
