# ADR 0043: A short-lived catalog cache in each gateway process

- Status: Accepted
- Date: 2026-12-16
- Supersedes: the "read per request" part of ADR 0019

## Context

ADR 0019 had the gateway read a project's catalog from the database on every request, so
that a change an administrator makes (disabling an account, replacing a credential,
re-pointing an alias, a new rate card) applies to the very next request. It said that a
cache would need explicit invalidation, not a time limit, and should wait for a
measurement.

ADR 0042 made that measurement. The catalog read is the largest a request makes (six
tables joined, with a correlated subquery for the rate card in force: about 1.4 ms to run
and 2.9 ms to plan on the development database). The
overhead hypothesis held up to about 12 requests a second per process, because each of a
request's round trips waits behind the other requests' work. The owner chose to relax ADR
0019 and keep each project's catalog for a second or two, rather than restructure the
routing snapshot's reads.

SPEC.md allows this: it asks for "a cached policy snapshot on the hot path" (3.2), that
a revoked key is refused "even if cached" (18.3; keys are not cached, below), and that
credential rotation needs no restart (it still needs none).

## Decision

Each gateway process keeps a project's catalog for at most `CATALOG_CACHE_SECONDS`
(default 2, from 0 to 10; 0 turns the cache off).

- **What is kept**: the catalog only. That is the project's aliases, their deployments
  and accounts, capability profiles, rate cards and *sealed* credentials. A credential is
  still opened per call, for the one deployment called, into a copy that is discarded
  (ADR 0017), so no opened credential is kept.
- **What is not**: virtual keys (a revoked key is refused on the next request, ADR
  0010), policy pointers (an activation or a rollback applies on the next request),
  quality evidence, output statistics, budgets, circuit state and rate limits.
- **Keyed by project id only.** The read behind an entry is scoped by that project and by
  the organization that owns each row, so one project's entry cannot answer for another.
- **Never served past its time.** An entry's age is counted from when its read began. An
  expired entry is not used even if the database is unreachable then: the request is
  refused with the usual retryable `503`, as before. A failed read keeps nothing.
- **Immutable.** A cached catalog is shared by concurrent requests, so its mappings are
  read-only. Circuit state is overlaid on a copy (as it already was).
- **Bounded**: at most 1,024 projects per process, least recently used out first.
- No single-flight. When an entry expires, the requests in flight each read the catalog
  once, as every request did before this change.

There is no invalidation. A change made in the console reaches every gateway process
within `CATALOG_CACHE_SECONDS`, with no coordination between the control API and the
gateways.

## Consequences

- Measured on the development stack (`docs/operations/load-tests.md`), against the same
  stack with `CATALOG_CACHE_SECONDS=0`: one request alone costs 25.3 ms of gateway time
  instead of 30.4, one process serves 64 requests a second instead of 56, and the overhead
  hypothesis now holds up to about 15 requests a second instead of 12. The pilot envelope
  supports 12 a second per process (it was 10).
- A change to the catalog takes up to 2 s to apply, not one request. The console, the API
  reference and the runbooks now say "within a few seconds". For an incident, disabling
  an account stops routing to it within 2 s; a credential revoked at the provider before
  its replacement is saved can fail requests in that window. Those failures are the
  provider refusing, recorded like any other provider error.
- A new alias, or a deployment newly added to one, is usable within 2 s too. The smoke
  tests configure each project before its first request; the one check that edits a
  catalog the gateway has already read (a credential copied to another account, then
  restored) waits out the cache after each edit. Without that wait, the first smoke run
  with the cache served the copied credential to the checks that came right after it.
- Several gateway processes may disagree for up to 2 s about a project's catalog. Each
  request is still routed within one consistent catalog.
- Rate cards change at midnight UTC by their `valid_from`; a request in the first 2 s of
  a day may be priced with the previous day's card.
- Lab's `lab_state` and `GET /v1/models` use the same cache. Both check the project's
  ownership or the caller's key on every call.
