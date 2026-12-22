# ADR 0046: Quality evidence has a sample size and an interval

- Status: Accepted
- Date: 2026-12-22

## Context

SPEC.md 7.8 asks for quality evidence with its sample size, and Phase 8 for "quality
priors with sample sizes" and "confidence and calibration". Until now a decision carried a
bare pass rate. A gate compared that rate with its bar, so 20 right out of 20 and 2,000
right out of 2,000 were the same evidence, and an explanation could not show which it was.

## Decision

1. **One statistics module**, `adaptive_router.statistics`, used by the engine, Tenax Lab,
   the canary guardrails and Insights, so an interval means the same thing everywhere. It is
   standard library only, has no randomness and uses one level, 95%:
   - one rate: the Wilson score interval;
   - two independent rates (canary arms): Newcombe's hybrid score interval;
   - two paired rates (two policies on the same cases): Newcombe's paired interval, with
     McNemar's exact test;
   - the median of paired differences (latency, cost): the sign-test interval, which
     assumes nothing about the distribution.
2. **A candidate's quality says what it rests on**: samples, interval, evaluation set and
   version, capability version, and when it was evaluated. The explanation schema is
   version 4. Stored decisions are left as they were.
3. **A policy chooses how careful to be.** `quality_basis` is `pass_rate` (the default, as
   before) or `lower_bound`. On a gate, `lower_bound` requires the lower end of the interval
   to reach `min_pass_rate`; a rate that passes while its lower end does not is refused with
   `QUALITY_LOWER_BOUND_BELOW_GATE`. On a `weighted` policy it scores the lower end. The
   published schema version stays 1, because the field is optional and its default is the
   old behaviour.
4. **Validation says when a gate cannot work**: `GATE_NEEDS_MORE_SAMPLES` (a warning) when
   even a perfect score on `min_samples` would not reach the bar, `GATE_UNREACHABLE` (an
   error) for a bar of 1, `QUALITY_BASIS_UNUSED` when nothing would read the field.
5. **The margin says when quality cannot separate the two best candidates**
   (`quality_intervals_overlap`). It is information: it never changes the choice, and the
   margin is still not a confidence.

## Consequences

- A `lower_bound` gate needs more examples than a `pass_rate` one: a perfect score reaches
  0.80 with 16 samples, 0.90 with 35 and 0.95 with 73.
- The interval covers sampling only: other inputs like these. It says nothing about inputs
  unlike these, a changed model behind the same name, or examples that leaked into the set.
  ADR 0049's calibration check on held-out cases exists because of that.
- The seed adds `quality-confident`, a policy with a `lower_bound` gate, as an example.
