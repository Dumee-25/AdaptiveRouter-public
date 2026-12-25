# AdaptiveRouter

The routing engine in [`packages/adaptive_router`](../../packages/adaptive_router).
It decides which deployment serves a request, and says why. Design rationale is
in [ADR 0014](../adr/0014-adaptive-router-is-a-pure-package.md); the gateway's
use of it is [ADR 0016](../adr/0016-routing-in-the-gateway.md). The behaviour is
SPEC.md section 7.

## The shape of a decision

```text
RoutingInputs (one immutable snapshot)             decide()                 Decision
  request features  (task class, input size,   1. pool
                     roles, streaming,         2. estimates          ->  selected deployment
                     max_tokens, named alias)  3. hard constraints       reason
  policy document                              4. strategy               every candidate:
  candidates        (capabilities, rate card,  5. ranking + margin         eligible? reasons,
                     latency prior, ...)                                   cost, latency, score
  quality results   (per set / deployment)                                 margin, flip conditions
  output statistics (rolling averages)                                     ranking (the backups)
```

`decide` is a pure function: no I/O, no clock, no randomness. The same snapshot
always gives the same decision, which is what makes a shadow decision comparable
to the served one.

## 1. The pool

The candidates are, in order of precedence: the one alias the client named; the
policy's `fixed_alias` and `fallback_aliases`; its `priority_order`; otherwise its
`allowed_model_aliases`. An alias the catalog does not have is reported as
`UNKNOWN_ALIAS`, not silently skipped.

## 2. Estimates

| Estimate | Rule |
|---|---|
| Input tokens | `ceil(characters / 4)`, labelled `chars_div_4_heuristic`. An approximation, and named as one |
| Output tokens (scoring) | The deployment's rolling average once it has the policy's `min_samples`; else the project and task class average once *it* has them; else `default_output_tokens`. Capped at the request's `max_tokens` |
| Output tokens (reservation) | The request's `max_tokens`; else the smaller of the policy's `max_output_tokens_bound` and the deployment's own limit |
| Cost | `Decimal`: `input x input_rate + output x output_rate`, per million tokens, from the deployment's rate card. The cost cap is held against the *reservation* bound, so a verbose answer cannot breach it |
| Latency | `ttfb + ms_per_output_token x output tokens` from the deployment's declared prior; either the duration or the TTFB, per the policy's `latency_metric` |

Every number carries its source (`price.source`, `price.verified`,
`output_tokens.source`), so an explanation says what was declared and what was
observed. Nothing here is a measurement of the deployment's own latency yet:
rolling latency and error rates are Phase 4.

## 3. Hard constraints

Applied **before** scoring and never traded against it. Every failing reason is
recorded.

| Reason | When |
|---|---|
| `UNKNOWN_ALIAS` | The pool names an alias the catalog lacks |
| `DEPLOYMENT_DISABLED` | The deployment is marked `enabled: false` |
| `PROVIDER_NOT_ALLOWED` | Not in the policy's `provider_allowlist` |
| `REGION_UNVERIFIED`, `REGION_NOT_ALLOWED` | A strict region rule needs a region that is both known **and verified**, and in the allowed list |
| `CAPABILITY_CHAT_MISSING`, `CAPABILITY_STREAMING_MISSING`, `CAPABILITY_SYSTEM_MESSAGES_MISSING`, `CAPABILITY_DEVELOPER_ROLE_MISSING` | The request (or the policy's `require_streaming_compatibility`) needs it |
| `MAX_TOKENS_EXCEEDS_LIMIT` | `max_tokens` is above the deployment's output limit |
| `CONTEXT_WINDOW_EXCEEDED` | Estimated input plus the reservation bound exceeds the window |
| `PRICE_UNKNOWN`, `PRICE_CURRENCY_UNSUPPORTED` | No rate card, or not USD. Unknown price means no way to bound cost, so it excludes |
| `COST_ABOVE_LIMIT` | The reservation cost exceeds `max_estimated_request_cost_usd` |
| `LATENCY_UNKNOWN` | No latency prior |
| `FIRST_BYTE_EXCEEDS_TIMEOUT`, `DEADLINE_EXCEEDED` | Predicted TTFB exceeds the policy's first-byte timeout, or (non-streaming) predicted duration exceeds `deadline_ms` |
| `QUALITY_GATE_FAILED`, `QUALITY_SAMPLES_TOO_FEW` | The current result is below the gate's bar, or has too few samples |
| `QUALITY_LOWER_BOUND_BELOW_GATE` | The pass rate reaches the bar, but the lower end of its 95% interval does not, and the gate asks for that (`quality_basis: lower_bound`, Phase 8, ADR 0046) |
| `QUALITY_EVALUATION_MISSING`, `QUALITY_EVALUATION_STALE` | No result, or only results for an older evaluation set or deployment capability version (the gate's `missing_evaluation: reject`; `warn` makes it a warning) |
| `QUALITY_EVIDENCE_REQUIRED` | `weighted` with a quality weight and `missing_quality: reject`, and no evidence |
| `CIRCUIT_OPEN` | The deployment's circuit breaker is open: it failed often enough recently that it is kept out until its cooldown ends (Phase 4, ADR 0024) |
| `BUDGET_INSUFFICIENT` | The reservation cost is more than the tightest hard budget of the project has left (Phase 4, ADR 0025) |

A result is valid only for the evaluation-set version and the deployment's
`capability_version` it was measured on; changing either makes it stale. Its interval is the
Wilson score interval of its pass rate and sample count, so 20 right out of 20 is not
certainty: the lower end is 0.84.

If nothing is eligible the decision is `NO_ELIGIBLE_CANDIDATE`. The gateway answers
`422 NO_ELIGIBLE_DEPLOYMENT`, except when what held the candidates back is transient or
spend: if any candidate was held back only by an open circuit, `503
UPSTREAM_UNAVAILABLE` with `Retry-After` (the cooldown); if every reason of some candidate
is `BUDGET_INSUFFICIENT` (or that and `CIRCUIT_OPEN`), `429 BUDGET_EXCEEDED`.

The engine itself reads nothing: the gateway puts which circuits are open and how much
budget is left into the snapshot it passes in, as it does for the catalog and evidence.

## 4. Strategies

| Strategy | Chooses | Margin recorded |
|---|---|---|
| `fixed` | `fixed_alias`; the fallbacks only if it is ineligible (`FIXED_FALLBACK`) | order positions |
| `priority` | The first eligible alias in `priority_order` | order positions |
| `lowest_estimated_cost` | The cheapest eligible; ties by latency, then alias | the two costs |
| `lowest_predicted_latency` | The fastest eligible by `latency_metric`; ties by cost, then alias | the two latencies |
| `weighted` | The highest weighted score (below) | score margin and flip conditions |
| (a named alias) | That alias, if eligible (`EXPLICIT_ALIAS`) | none |

### Weighted

```text
score(c) = w_cost * u_cost + w_latency * u_latency + w_reliability * u_reliability + w_quality * u_quality
```

Each utility is in `[0, 1]`, scaled against the **policy's fixed reference
ranges** (`normalization`), clamped: `u = (max - x) / (max - min)` for cost and
latency, `(x - min) / (max - min)` for reliability and quality. Because the
ranges are part of the published policy, a score means the same on the next
request.

- **Unknown reliability scores as the bottom of its range**, not as perfect.
- **Missing quality is never a free 100%.** `conservative_prior` scores it 0,
  `disable_weight` drops the objective for everyone and renormalises the other
  weights (recorded as `quality_weight_disabled`), `reject` excludes the candidate.
- **Quality is the pass rate, or the lower end of its interval** when the policy says
  `quality_basis: lower_bound`: a small sample then has to be better to score the same.
- Ties (scores equal to 9 decimal places) break by lower cost, then lower
  latency, then alias.

**A note on choosing ranges.** Utilities saturate at the ends of the range, so a
cost range far wider than real per-request costs makes every candidate look
equally cheap, and the cost weight stops mattering. Pick the range from the
costs the workload actually has. (The seeded policies use 0.001 USD; at 0.01 the
choice flipped on a 0.0005 margin once observed outputs were short.)

## 5. The explanation

`Decision.to_dict()` is what is stored and returned, with
`schema_version: 4`. Version 3 lacked what a candidate's quality rests on and the
`QUALITY_LOWER_BOUND_BELOW_GATE` reason (Phase 8, ADR 0046). Version 1 lacked the Phase 4 reason codes and
`budget_remaining_usd`, the tightest hard budget's remaining amount when the project has
one. Version 2 lacked `request`, the features the decision was made from (Phase 6): the
input length in characters, the message roles, `max_tokens`, whether the request streamed
and the alias it named, if any. Never content. Tenax Lab replays a recorded decision from
them exactly; for older decisions it infers what it can and says so (ADR 0030). Stored
decisions of earlier versions are left as they were. It holds fields the engine
computed, not prose:

```json
{
  "schema_version": 4,
  "policy": {"name": "balanced-support", "version": 2},
  "strategy": "weighted",
  "task_class": "classify",
  "selected_deployment": "mock-fast",
  "selection_reason": "HIGHEST_ELIGIBLE_WEIGHTED_SCORE",
  "selected_score": 0.9755,
  "ranking": ["mock-fast", "mock-premium"],
  "estimates": {"input_tokens": {"tokens": 15, "source": "chars_div_4_heuristic"}},
  "candidates": [
    {"deployment": "mock-fast", "eligible": true, "provider": "mock",
     "estimated_cost_usd": "0.00000690", "predicted_latency_ms": 298,
     "price": {"source": "admin_declared", "verified": false},
     "quality": {"value": 0.97, "source": "gate_result", "samples": 200,
                 "interval": {"confidence": 0.95, "lower": 0.9361, "upper": 0.9862},
                 "evaluation_set": "support-classify-examples", "evaluation_set_version": 2,
                 "capability_version": 1, "evaluated_at": "...", "scored": 0.97},
     "utilities": {"cost": 0.9931, "latency": 0.9867, "reliability": 0.94, "quality": 0.97},
     "contributions": {"cost": 0.3476, "latency": 0.296, "reliability": 0.235, "quality": 0.097},
     "score": 0.9755},
    {"deployment": "local", "eligible": false, "reasons": ["QUALITY_GATE_FAILED"]}
  ],
  "margin": {
    "runner_up_deployment": "mock-premium",
    "score_margin": 0.0493,
    "quality_intervals_overlap": true,
    "flip_conditions": [
      {"objective": "cost", "achievable": true, "runner_up_needs": {"estimated_cost_usd": "..."}},
      {"objective": "reliability", "achievable": false, "reason": "REQUIRED_UTILITY_ABOVE_BOUND"}
    ]
  },
  "request": {"input_chars": 60, "roles": ["user"], "max_tokens": null,
              "streaming": false, "explicit_alias": null},
  "evaluation_ms": 0.31
}
```

**The margin** is the score gap to the runner-up, with one flip condition per
weighted objective: the value the runner-up would need on that objective *alone*
to tie. The score is a weighted sum, so the required gain on objective *i* is
`margin / w_i`, converted back to the objective's unit through the policy's
range; if that exceeds the range, or the weight is 0, it is `achievable: false`.
It is **not** a confidence or a probability, and is not labelled as one.
`quality_intervals_overlap` says whether the evidence can tell the two candidates' quality
apart at all; it never changes the choice. The
`ranking` after the selected alias lists the eligible backups, in the order the
gateway falls back to them before the first byte (ADR 0023).

## Statistics, canaries and samples (Phase 8)

Three more pure modules, shared so that every part of Tenax computes them the same way:

- `statistics`: 95% intervals for a rate, a difference of two rates (independent or paired)
  and a median, and McNemar's exact test. The engine, Lab's comparisons, the canary
  guardrails and Insights all use it ([ADR 0046](../adr/0046-quality-evidence-has-a-sample-size-and-an-interval.md)).
- `canary.assign_arm` and `in_sample`: whether a request belongs to a canary's candidate, or
  to a live shadow sample. A hash of the two ids, never a random draw, so it can be
  recomputed from the ledger.
- `canary.loosened_constraints`: every hard constraint one policy relaxes compared with
  another. A canary's candidate may relax none
  ([ADR 0047](../adr/0047-policy-canaries.md)), and Lab never calls a policy that relaxes one
  an improvement ([ADR 0049](../adr/0049-showing-that-a-policy-is-better.md)).

## Stored snapshots (Phase 6)

`adaptive_router.snapshots.RoutingSnapshotDocument` is the snapshot as a document: the
catalog's candidates (with deployment ids, names, models and upstream hosts as labels),
the evidence per task class keyed by deployment (evaluation sets, quality results,
output-length statistics), circuit state and the remaining budget. `inputs(request,
policy)` maps the evidence onto aliases exactly as the gateway's `RoutingService` does,
so a decision made from a stored snapshot equals the one the gateway would have made from
the same state. Tenax Lab captures one per run, stores it with the run, and makes every
decision of the run from it; its canonical JSON has a SHA-256 digest that the report
shows. It holds no credential, no URL beyond the host and no request content.

## Verification

The suite under `packages/adaptive_router/tests` covers each constraint and
strategy, the quality gate's stale/missing rules, the margin arithmetic, the
SPEC.md 7.7 worked example (the runner-up needs a predicted latency of 1740 ms),
and 400 seeded random scenarios checked against an independently written
oracle.

## Not yet

Rolling latency and reliability learned from observed traffic (Insights' *Calibration* shows
where a declared prior is off, but a person corrects it); contextual or learned selection,
left out of Phase 8 on purpose
([ADR 0050](../adr/0050-no-contextual-bandit.md)); an LLM classifier for task class (the task
class is the caller's, validated against a whitelist). Circuit breakers and budgets act
as hard constraints from Phase 4; rate limits act at admission, before routing.
