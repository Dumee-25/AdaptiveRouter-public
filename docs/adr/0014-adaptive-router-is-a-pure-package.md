# ADR 0014: AdaptiveRouter is a pure package

- Status: Accepted
- Date: 2026-10-12

## Context

SPEC.md section 7 puts the routing decision at the centre of the product, and
asks for three things of it: it must be explainable from stored fields (7.7), it
must be reproducible so a shadow policy can be compared with the served one
(7.10), and hard constraints must never be traded against a score (7.2). The
same logic is needed in three places: the gateway on the hot path, the control
plane when it validates a policy before publishing it, and later Tenax Lab when
it replays a workload.

## Decision

The engine lives in `packages/adaptive_router` as a pure Python package with no
I/O, no clock and no global state. `decide(inputs) -> Decision` is a function of
one immutable snapshot: the request's features, the policy document, the
candidates, the quality results and the output-token statistics. Everything that
touches state (reading policies, writing decisions) is in the gateway.

- **The snapshot is the unit of reproducibility.** The served decision and the
  shadow decision are computed from the *same* snapshot, so a difference between
  them is the policies' difference, not the data's.
- **Hard constraints first, and all reasons.** A candidate is filtered before it
  is scored, and every failing reason is recorded, not just the first. A
  candidate that cannot be shown to satisfy a requirement is ineligible: an
  unknown price, an unverified region and a missing evaluation all exclude.
- **Money is `Decimal`, scores are `float`.** Cost estimates use `Decimal`
  throughout (SPEC.md 12.2). Utilities and weights are bounded floats.
- **Fixed reference ranges.** The weighted strategy normalises against ranges
  published in the policy, never against whichever candidates are present, so a
  score means the same from one request to the next.
- **Determinism.** Ties break on cost, then latency, then alias. Scores within
  1e-9 are equal. There is no randomness.
- **One schema, versioned.** The policy document and the explanation both carry a
  schema version. The control API and the gateway import the same models, so
  what is validated at publish time is exactly what is applied at request time.

## Alternatives considered

- **The engine inside the gateway.** Simplest, but the control API would then
  re-implement validation, and Lab could not replay decisions without importing a
  web service.
- **A routing service the gateway calls.** Adds a network hop and a failure mode
  to the hot path for no benefit at this scale.

## Consequences

- The engine is tested without a database or network, including a
  property-style suite that compares it with an independently written oracle over
  400 seeded random scenarios, and the SPEC.md 7.7 worked example.
- Anything the engine needs must be in the snapshot. Health and circuit state
  (Phase 4) will arrive as more snapshot fields, not as engine I/O.
- The package depends only on Pydantic. Both services install it by path; their
  Docker images are built from the repository root for that reason.
