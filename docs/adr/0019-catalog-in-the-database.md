# ADR 0019: The deployment catalog lives in the database, per organization and project

- Status: Accepted; reading the catalog on every request is superseded by ADR 0043 (kept up to 2 s)
- Date: 2026-10-17

## Context

Through Phase 2 the gateway's catalog was a JSON file: one set of deployments, with
credentials named by environment variable. Phase 3 replaces it with a catalog that
organizations manage themselves (SPEC.md 6.1, 10.4, 19: "model deployment catalog
management (replacing the seeded catalog)"), so that two organizations can have
different providers, credentials, models and aliases behind the same gateway.

## Decision

**Four layers, each owned by the right party.**

| Layer | Table | Owned by | Says |
|---|---|---|---|
| Provider account | `provider_accounts` | organization | Where to call (`base_url`), how to speak to it (`provider_type`, today `openai_compatible`), the vendor label policies use (`vendor`), the sealed credential, and a status: `pending`, `active`, `failed` or `disabled` |
| Deployment | `deployments` | organization | One callable model on an account: the upstream model id, region (and whether it is verified), timeouts, a latency prior, a reliability prior, `enabled` |
| Capability profile and rate card | `capability_profiles`, `rate_cards` | organization | What the deployment supports (chat, streaming, stream usage, system and developer roles, context window, output limit) and what it costs. Both are history: a new row supersedes, nothing is edited |
| Alias | `model_aliases`, `alias_deployments` | project | The name a project's clients use, mapped to one or more deployments in priority order |

Provider accounts and deployments belong to an *organization* and can be shared by
its projects; aliases belong to a *project*, and an alias can only point at a
deployment of the same organization (a composite foreign key, not an application
check). Two organizations can use the same alias name for different models.

**Every claim about a model is declared, and says so.** Prices carry a `source` and
a `verified` flag, latency and reliability are priors, capabilities have a source;
the router's explanation repeats them. Nothing is probed to fill them in.

**A capability version ties evidence to what it measured.** Changing a
deployment's model id, capabilities or limits adds a capability profile and bumps
`capability_version`. A quality result is valid only for the version it ran on, so
changing a model correctly makes the old result `QUALITY_EVALUATION_STALE` instead
of silently vouching for something it never tested.

**Evidence is keyed by deployment, not by alias.** `quality_gate_results` and
`output_token_stats` were keyed by the Phase 2 catalog alias. An alias is a
project's name for whatever it currently points at, so a result cannot belong to
it: the same alias can be re-pointed, and two projects can share a deployment.
Migration `0005` re-keys both by deployment id (the nil UUID stands for the
task-class aggregate of the output statistics). They held only Phase 2 development
data (synthetic results and averages that
rebuild themselves from traffic), so the migration recreates them empty and the
development seed refills the first, rather than converting.

**One usable deployment serves each alias.** For an alias the gateway uses the first
deployment, by priority, that is enabled, whose account is `active`, whose endpoint
passes the egress rules and whose timeouts satisfy `connect < first byte <=
deadline`. If none is usable the primary is kept, marked disabled, so the refusal
can name it (`DEPLOYMENT_DISABLED`). The other entries are the failover order Phase
4 will use; until then they take over only when the primary is not usable at all.

**Read per request, fail closed, re-checked at use.** The gateway builds the project's
catalog from the database for every request, in the same snapshot as the policy
pointers and evidence; nothing is cached, so editing a model, disabling an account
or replacing a credential takes effect on the next request, which is the "rotation
without restarting the gateway" of SPEC.md 10.4. The control API validates when it
saves, and the gateway does not rely on that: it re-applies the egress allowlist
and the timeout rule at the moment of use, and a row that fails them makes that
one alias unroutable (logged) rather than the request or the other aliases fail.

**Egress stays operator-controlled.** Administrators choose a provider's address, but
only from hosts the operator listed in `UPSTREAM_ALLOWED_HOSTS` (ADR 0011). A
tenant cannot add a host, so Phase 3 introduces no tenant-supplied URL.

**Health is a sample, not a status.** `deployment_health` stores the result of each
verification (ok or failed, latency, a fixed-vocabulary error code, never a provider
body). Live health and circuit breaking are Phase 4.

## Consequences

- The `DEPLOYMENTS_FILE` setting, `api_key_env` and `deployments.dev.json` are gone.
  The development stack gets its catalog from `seed_data/catalog.json`, written by
  the seed job into the same tables an administrator edits.
- Creating a catalog takes work: an account, a deployment and an alias before a
  request can be routed. The console's overview shows what is missing.
- Reading the catalog on every request adds a query per request. It is small and
  indexed and, like key lookup (ADR 0010), is the price of changes applying
  immediately; a cache needs explicit invalidation, not a TTL, and should be added
  only after measuring.
- `provider_type` is constrained to `openai_compatible`, because that is the only
  adapter. A second adapter (Phase 4) widens the constraint in a migration.
- DNS rebinding is still not defended against: the allowlist is by host name, and
  a name the operator approved is trusted to resolve to the place they meant.
  Resolved-address checks matter once organizations can name hosts the operator
  has not reviewed, which is not the case here.
- A policy's `provider_allowlist` is matched against `vendor`, a free label that
  administrators set, so it is a policy convenience and not an assurance of who
  actually operates the endpoint.
