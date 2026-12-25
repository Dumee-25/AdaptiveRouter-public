# ADR 0049: What counts as showing that a policy is better, and whether priors are right

- Status: Accepted
- Date: 2026-12-22

## Context

Phase 8 is done when "measured comparisons demonstrate an improvement with uncertainty and
failure analyses", with "no degradation of fixed compliance constraints"; SPEC.md 7.9 adds
confidence intervals, calibration and dataset leakage checks. Lab's reports listed policies
side by side and left the reader to judge whether a gap meant anything.

## Decision

1. **Live runs get a paired comparison** with the run's first policy: the report's
   `comparison`. Simulated and replayed runs get none. An interval over draws from declared
   priors would present an assumption as evidence.
2. **The unit is the case**, by its first call. Repetitions measure a provider's variability
   and would make the interval falsely narrow.
3. **A refused or failed case is not correct.** Otherwise a policy could improve by declining
   the hard ones.
4. **An improvement is claimed only if all of these hold**: the interval of the difference is
   above zero; McNemar's exact test gives p < 0.05; the cases were held out; and no hard
   constraint was loosened. Anything else is "not shown", which is not "no difference".
5. **Leakage check.** The worker opens the items of the evaluation sets behind the policies'
   gates, leaves out cases with the same words, and reports only how many. If the items cannot
   be read, the comparison is `unverified` and claims nothing.
6. **Failure analysis**: how the policy was wrong (wrong answer, failed call, refusal), the
   cases it broke and fixed relative to the reference, by id, and the result per task class.
7. **Quality priors are checked on the same held-out cases** (`calibration` in the report):
   the rate a gate acts on against the rate measured here, with the interval of the difference.
8. **Router estimates are checked against traffic** (Insights, *Calibration*): reliability,
   latency and cost as predicted at decision time against what the chosen deployment's first
   call did, per deployment. It is computed when read and changes no prior.
9. **`intent-held-out`** is a new workload: 80 synthetic labelled tickets, 20 per class,
   written once and not adjusted to the result.

## Consequences

- On the mock, `quality-gated` against `labels-cheapest` (the same two labelers without the
  gate) is right on 46 of 80 held-out cases against 35: 13.8 points, 95% interval 3.7 to
  23.2, p = 0.013. The gate costs more per call, and the report shows that too.
- The same run shows that **the evidence behind that gate does not hold**: `mock-labeler`
  passed all 24 items of the seeded evaluation set and 57.5% of the held-out cases. The set
  is too easy, and a gate cannot tell. A new gate should be checked this way before it is
  trusted.
- Both labelers are keyword rules in a mock. This demonstrates the method, not that any real
  model or policy is better.
- Exact wording is all the leakage check can see: paraphrases are not found.
- Several policies against one reference are each judged at 95%, without correction. The
  report says that the chance of a false alarm is then higher.
