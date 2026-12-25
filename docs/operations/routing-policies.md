# Routing policies

How routing is configured and operated. The engine's behaviour is in
[`docs/architecture/adaptive-router.md`](../architecture/adaptive-router.md); the
decisions behind this are ADRs
[0015](../adr/0015-policy-versions-and-lifecycle.md) and
[0016](../adr/0016-routing-in-the-gateway.md).

> Policies belong to a **project**, and each organization manages its own. Use the
> console (*Routing > Policies*), the role-checked
> [control API](../api/control-api.md), or, with database access,
> [`app.policy_cli`](#operating-policies-from-a-terminal). Setting up the models a
> policy chooses among is in [Connect](connect.md).

## A policy document

A policy is a JSON document, validated against the shared schema
(`schema_version: 1`) before it can be published. The seeded
[`balanced-support`](../../services/control_api/seed_data/policies/balanced-support.json),
abridged:

```json
{
  "schema_version": 1,
  "name": "balanced-support",
  "routing": {
    "strategy": "weighted",
    "allowed_model_aliases": ["mock-economy", "mock-fast", "mock-premium", "local"],
    "objective_weights": { "cost": 0.35, "latency": 0.3, "reliability": 0.25, "quality": 0.1 },
    "normalization": {
      "type": "fixed_bounds",
      "expected_cost_usd": { "min": 0.0, "max": 0.001 },
      "expected_latency_ms": { "min": 100, "max": 15000 },
      "reliability": { "min": 0.5, "max": 1.0 },
      "quality": { "min": 0.0, "max": 1.0 }
    },
    "missing_quality": "conservative_prior",
    "output_token_estimate": {
      "source": "rolling_average", "min_samples": 5,
      "default_output_tokens": 150, "max_output_tokens_bound": 1024
    }
  },
  "constraints": {
    "max_estimated_request_cost_usd": "0.10",
    "deadline_ms": 25000,
    "provider_allowlist": ["mock", "ollama"],
    "unknown_price_behavior": "reject",
    "quality_gates": [
      { "task_class": "classify", "evaluation_set": "support-classify-examples",
        "min_pass_rate": "0.95", "min_samples": 100, "missing_evaluation": "reject" }
    ]
  },
  "reliability": {
    "max_total_attempts": 2,
    "retry_transient_statuses": [429, 502, 503, 504],
    "fallback_before_first_byte": true,
    "fallback_after_first_byte": false,
    "timeout_connect_ms": 3000,
    "timeout_first_byte_ms": 12000
  }
}
```

| Section | What it controls |
|---|---|
| `routing.strategy` | `fixed`, `priority`, `lowest_estimated_cost`, `lowest_predicted_latency`, `weighted` |
| `routing.allowed_model_aliases` | The pool `tenax/auto` and `tenax/<class>` choose among |
| `routing.objective_weights`, `normalization` | `weighted` only. Weights are non-negative and sum to 1; the ranges are the fixed bounds utilities are scaled against |
| `routing.missing_quality` | What a missing quality estimate means: `conservative_prior`, `disable_weight`, `reject`. Required when the quality weight is above 0 |
| `routing.quality_basis` | `weighted` with a quality weight only: score the measured `pass_rate` (the default) or the `lower_bound` of its 95% interval, which favours evidence from more examples |
| `routing.output_token_estimate` | The two output-token numbers (scoring and reservation). `max_output_tokens_bound` is also the limit sent to the provider when a request has no `max_tokens`, so it caps how long such an answer can be |
| `constraints` | Hard constraints: cost cap, deadline, provider and region allowlists, streaming compatibility, quality gates. A gate's `quality_basis: "lower_bound"` asks that the lower end of the interval reach `min_pass_rate`, not just the rate itself ([ADR 0046](../adr/0046-quality-evidence-has-a-sample-size-and-an-interval.md)) |
| `reliability` | The timeout budget (`connect < first byte <= deadline`), which also caps the upstream call. `max_total_attempts` bounds the upstream calls of one request; `retry_transient_statuses` lists the statuses worth another try; `fallback_before_first_byte` lets `tenax/auto` fall back through the ranking ([resilience and spend](resilience-and-spend.md)) |

Validation rejects a document with weights that do not sum to 1, an
inconsistent timeout budget, a pool alias the catalog does not have, a provider
allowlist matching nothing in the pool, a gate whose evaluation set does not
exist for that task class, and more (each with a stable code, e.g.
`WEIGHTS_DO_NOT_SUM_TO_ONE`).

## What the catalog must say

A deployment is chosen only if the router can show it satisfies the policy. The
catalog is each organization's own, managed in the console or the API
([Connect](connect.md), [ADR 0019](../adr/0019-catalog-in-the-database.md)); a
policy's aliases are the project's aliases. Beyond how to call it, a deployment
(and the provider account it runs on) declares:

| Field | Used for |
|---|---|
| The account's vendor label | The policy's `provider_allowlist` |
| `region`, `region_verified` | A strict `allowed_regions` rule needs a region that is verified |
| `capability_version` | Quality results are valid only for the version they ran on. Changing the model, capabilities or limits makes a new version |
| `context_window`, `max_output_tokens` | `CONTEXT_WINDOW_EXCEEDED`, `MAX_TOKENS_EXCEEDS_LIMIT`, the reservation bound |
| Rate card | Cost, in `Decimal`. `source` and `verified` are shown in every explanation |
| `latency_prior` | `ttfb_ms + ms_per_output_token x tokens` |
| `reliability_prior` | The reliability utility. Unknown scores as the bottom of the range |
| Enabled, and the account's status | A disabled deployment, or one on an account that is not verified, is `DEPLOYMENT_DISABLED` |

Everything in the development catalog (`services/control_api/seed_data/catalog.json`)
is **declared**: the three `mock-*` rows price fictional models, and `local`
carries an *administrator's estimate* of infrastructure cost (a local model has
no price list, and is not described as free unless someone declares a zero rate).

## Operating policies

In the console, *Routing > Policies* is the project's current state: which policy is the
default, which versions are in force, and whether observe mode is on. A policy's page
lists its versions with **View**, **Activate…** and **Observe…**, **Make this the
default**, **Roll back…**, and **Compare two versions** (a line diff). *New policy* offers
templates and a JSON editor; **Check** runs the same validator as the API and names each
problem by path and code, and nothing is stored until you publish. The same operations
are in the [control API](../api/control-api.md#endpoints):

| Console | API | Role needed |
|---|---|---|
| Check | `POST .../policies/validate` | engineer and above |
| Publish | `POST .../policies` | admin and owner |
| Activate, Roll back, Make default, Observe, Turn observe mode off | `POST .../versions/{n}/activate`, `.../rollback`, `PUT .../default-policy`, `PUT`/`DELETE .../shadow-policy` | admin and owner |
| View policies and versions | `GET .../policies` | analyst and above |

Every change is an audit event under the person who made it.

### Operating policies from a terminal

The operator tool runs inside the control-api image (or from a checkout with
`DATABASE_URL` pointing at the published Postgres port). It needs database access
and does no sign-in or role check, so it is for the machine that can already reach the
database. Every command acts on the project (`--project <id>` if there is more than
one), and every change is an audit event under `--actor`.

```bash
docker compose run --rm --no-deps control-api python -m app.policy_cli list
```

```text
balanced-support: v1 (active)  v2  [default]
cheapest: v1 (active, shadow)
escalation: v1 (active)
fastest: v1 (active)
```

| Command | Effect |
|---|---|
| `list` | Policies, versions, which is active, the default and the shadow |
| `validate FILE` | Check a document against the schema, catalog and evidence. Changes nothing |
| `publish FILE [--activate]` | Add the document as the next immutable version. An identical document adds nothing |
| `activate POLICY VERSION` | Make that version the one new requests use |
| `rollback POLICY` | Re-activate the version before the active one |
| `default POLICY` | The policy `tenax/auto` routes under |
| `shadow POLICY VERSION` / `shadow --clear` | The version observe mode evaluates, or stop |

Publishing never changes what is served; activating does, from the **next
request**, with no restart. A request keeps the version it started under. A
published version is never edited: a database trigger rejects `UPDATE` and
`DELETE` on it, so "rolling back" is moving a pointer to an earlier row.

`validate` and `publish` (in the CLI, the API and the console alike) check a policy
against the project's own catalog (its aliases, their vendors and regions) and
evidence in the database, so a policy cannot name a model the project does not have.

### The seed

`docker compose up` runs the seed job, which creates the development organization's
catalog (see [Connect](connect.md)), publishes the policies below and records
the synthetic quality evidence. It is idempotent and **never
overrides an operator**: a policy that has an active version keeps it, and a
default or shadow pointer that has ever been set or cleared stays as left. If a
seed document changed since it was last published, the new version is added and
reported as "not activated"; promote it with `activate`.

## What is seeded

| Policy | Strategy | For |
|---|---|---|
| `balanced-support` (default) | `weighted`: cost 0.35, latency 0.30, reliability 0.25, quality 0.10; classify is gated at 95% | General traffic |
| `cheapest` (the shadow) | `lowest_estimated_cost` | Cost-sensitive bulk work; also what observe mode compares against |
| `fastest` | `lowest_predicted_latency` | Latency-sensitive calls |
| `escalation` | `weighted`: reliability 0.5, quality 0.3 | Work that must not fail |
| `failover` | `priority`, over deployments that fail | Seeing a fallback ([resilience](resilience-and-spend.md)) |
| `quality-gated` | `lowest_estimated_cost` with a 0.90 gate on `support-intents` | Seeing a gate act on a Lab result ([Lab](lab.md)) |
| `labels-cheapest` | The same two labelers with no gate | The reference to compare `quality-gated` with |
| `quality-confident` | The same, with a `lower_bound` gate at 0.80 | An example of `quality_basis` |

The quality results are **synthetic fixtures**, not measurements of any model
(Tenax Lab measures them). For the `support-classify-examples`
set (200 examples, scored by exact match):

| Deployment | Result | Valid for | Effect on `tenax/classify` |
|---|---|---|---|
| `mock-premium` | 0.99 | the current set | passes |
| `mock-fast` | 0.97 | the current set | passes |
| `local` | 0.91 | the current set | `QUALITY_GATE_FAILED` (below 0.95) |
| `mock-economy` | 0.96 | **an older set version** | `QUALITY_EVALUATION_STALE` |

## Seeing it work

Three workloads, one key, different choices for stated reasons (the development
stack names the choice in a header):

```bash
KEY=tx_test_dev_only_key_for_local_use_0000000000000000000
chat() { curl -s -D - -o /dev/null http://127.0.0.1:18080/v1/chat/completions \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" "$@" | grep -i x-tenax; }

# 1. classification: the quality gate removes `local` (0.91) and `mock-economy` (stale)
chat -d '{"model":"tenax/classify","max_tokens":20,"messages":[{"role":"user","content":"Is this a refund request? Order 4471."}]}'
# x-tenax-model: mock-fast

# 2. a long document: only `mock-premium` has a context window it fits in
python -c "import json;print(json.dumps({'model':'tenax/summarize','max_tokens':200,'messages':[{'role':'user','content':'A long report. '*3000}]}))" > long.json
chat -d @long.json
# x-tenax-model: mock-premium

# 3. cost-sensitive: the cheapest policy, which prefers the local model
chat -H "x-tenax-policy: cheapest" -d '{"model":"tenax/summarize","max_tokens":40,"messages":[{"role":"user","content":"Summarise: the printer is out of toner."}]}'
# x-tenax-model: local   (if Ollama is not running, the next eligible deployment serves)
```

## Reading decisions

Each routed request leaves a row in `routing_decisions` (and, with a shadow
policy, in `shadow_decisions`), keyed by the `x-tenax-request-id`:

```bash
docker compose exec postgres psql -U tenax -d tenax -c "
SELECT selected_alias, reason, margin->>'runner_up_deployment' AS runner_up,
       margin->>'score_margin' AS margin
FROM routing_decisions ORDER BY created_at DESC LIMIT 5"

docker compose exec postgres psql -U tenax -d tenax -c "
SELECT s.request_id, s.served_alias, s.would_select_alias, s.estimated_cost_usd
FROM shadow_decisions s ORDER BY s.created_at DESC LIMIT 5"
```

`candidate_snapshot` is the full explanation: every candidate's eligibility,
reasons, estimates, utilities and score. It holds **no request content**.

## Observe mode

To adopt Tenax without changing what serves traffic: make a `fixed` policy (the
model you use today) the default, publish the policy you are considering, and
observe it (*Observe…* on a version in the console, or `shadow` in the CLI). Served
traffic is untouched; each routed request also records what the shadow policy would
have chosen, with estimated cost and latency, and **no upstream call**. The
difference is an *estimate*, not a measured saving: the shadow route was never
executed and its output quality never observed. When you are satisfied, make the
observed policy the default.

## Changing a policy with evidence

From cheapest and safest to most telling. Each step can stop the change.

1. **Compare in Lab.** A live benchmark on labelled cases, with the version in force as the
   first policy. The report says whether the new one is better, by how much, with what
   uncertainty, and which cases it breaks ([Lab](lab.md#is-it-better)). This is the only step
   that measures **answer quality**.
2. **Observe it**, then, if you want measurements instead of estimates, approve **live
   shadow**.
3. **Run a canary** on a small share of real requests, watched by guardrails.
4. **Promote** it.

### Live shadow

An owner or administrator can approve extra calls for the current shadow version, on
**Insights → Observe mode** or with `PUT /projects/{id}/live-shadow`. For a share of the
requests whose routes differ, the gateway then also calls what the shadow policy chose, after
the application has its answer ([ADR 0048](../adr/0048-live-shadow-calls.md)).

> **It costs money and shares content.** Every extra call may be billed, and a copy of the
> application's request goes to a model its policy did not choose. Approving asks you to
> confirm both.

| Limit | Set by |
|---|---|
| Hosts that may be called | The operator: `LIVE_SHADOW_ALLOWED_HOSTS` (empty: none) |
| Share of requests (1 to 50%), US dollars per UTC day, days (1 to 30) | The approval |
| Region, provider, price, budget, circuit and quality gate | The policy in force, exactly as for a served request |

Choosing another shadow policy, or clearing it, ends the approval. The daily limit counts what
was already spent today under an earlier approval. The page then shows, for the same requests
on both routes, the difference in failures, latency and cost with intervals, and how often the
answers were identical. **Identical is not the same as right**: live requests have no known
answer.

Shadow calls also use the project's budgets and the deployment's rate and concurrency caps, and
their failures count towards its circuit breaker.

### Canaries

*Canary* on a policy's page, or `POST /projects/{id}/policies/{name}/canaries`, serves a share
(1 to 50%) of the requests that policy governs under another of its published versions
([ADR 0047](../adr/0047-policy-canaries.md)).

- **It starts at the first guardrail check**, within `CANARY_CHECK_SECONDS` (10), and is served
  only while the checks keep running. If the `lab-worker` stops, the gateway goes back to the
  active version by itself after two minutes.
- **A candidate that loosens a hard constraint is refused.** The message names it.
- **It rolls itself back** when the candidate fails clearly more often than the active version,
  is clearly slower, or costs more than allowed. The limits are set when it starts.
- **Promote** is refused while a guardrail is breached, and with too few requests unless you
  accept that.
- Changing the share starts the comparison again.
- A request that names a model alias is never part of a canary.
- `rollback`, `activate` or a new version in force ends it.

The guardrails compare failures, latency and cost. They cannot see a worse answer: do step 1
first.

## Limits

- Fallback follows the ranking of one decision, before the first byte only, and
  only for `tenax/auto` and `tenax/<task-class>`; a named alias is never replaced.
- Latency and reliability are declared priors, not live measurements. **Insights →
  Calibration** shows where they are off; correcting one is a change to the deployment.
- Output lengths are learned only from provider-reported usage on completed
  requests; a new deployment starts from the policy default.
- Policies are edited as JSON with server-side validation, not through a form for
  every field ([ADR 0021](../adr/0021-web-console-server-side-only.md)). There are
  no stored drafts: **Check** validates, publish stores.
- One canary per policy at a time, and one shadow version per project.
