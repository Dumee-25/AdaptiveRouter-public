# ADR 0050: No contextual bandit, and no quality feedback table, in Phase 8

- Status: Accepted
- Date: 2026-12-22

## Context

SPEC.md section 19 allows contextual bandits in Phase 8 "only if evaluation methodology is
defensible", and section 7.9 lists the steps before one. Section 12.1 lists a
`quality_feedback` table, which no phase's deliverables name.

## Decision

**Neither is built.** Learned selection would need three things that are missing:

- **A reward.** Live requests carry no right answer. Failures, latency and cost are observed,
  so a bandit would optimise those and drift to the cheapest deployment that answers at all,
  with nobody measuring the answers. Agreement between two models is not a reward either.
- **Exploration that can be evaluated offline.** The router is deterministic, so logged
  decisions have no propensities, and off-policy estimates over them would not be valid.
  Randomising live traffic to get them is an owner's decision about their customers' requests.
- **Real data.** Everything measured in this repository comes from a synthetic mock.

What Phase 8 has instead is a person changing a policy with evidence: labelled comparisons on
held-out cases (ADR 0049), live shadow (ADR 0048), then a canary (ADR 0047).

`quality_feedback` is left out because nothing would write or read it: the gateway has no
feedback endpoint, and AGENTS.md allows no table before the phase that uses it.

## Consequences

- Priors are still declared or measured by hand. *Calibration* shows when one is off, and a
  person corrects it.
- Revisit this when a project has a labelled outcome per live request (user feedback or a
  downstream result) and accepts a small randomised share. Canary assignment is already a
  recorded, recomputable probability, which is the propensity such a method would need.
