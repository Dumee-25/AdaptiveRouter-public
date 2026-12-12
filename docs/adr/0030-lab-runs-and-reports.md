# ADR 0030: Tenax Lab runs: kinds, labels, the worker and the live boundary

- Status: Accepted
- Date: 2026-12-12

## Context

SPEC.md section 15 and the Phase 6 entry of section 19 ask for a playground, a fixture
benchmark harness, baseline comparisons, controlled policy simulations and replay with
exports, and quality-gate evaluation runs. The reports must be reproducible and must say how
every number was obtained: **simulated**, **replayed** or **live measured** (15.4). Live
benchmarking is allowed only with explicit approval of spend and privacy, and the gateway's
hot path must not carry long-running work.

## Decision

### Three kinds of run, one label each

| Kind | Inputs | What is computed | Row `measurement` | Label |
|---|---|---|---|---|
| `simulated` | a versioned synthetic workload, a seed, repetitions | the router's real decision on the stored snapshot; outcome, latency and cost **drawn** from each deployment's declared priors and reliability | `simulated` | `simulated` |
| `replayed` | a window of the project's recorded requests (origin `api`, at most 31 days, at most 2,000) | the router's decision on each recorded request's features; where it chose what was served, the recorded outcome, latency and cost | `measured` where the choice matches, `estimated` otherwise | `replayed` |
| `live` | a versioned synthetic workload | the router's decision on the stored snapshot; the call made through the gateway now | `measured` | `live measured` |

The label is on the run, in the report, on every CSV row (its first column) and in every
chart caption in the console. A simulated or estimated number is never presented as a
measurement, and a replay never claims an outcome for a choice the recorded traffic did not
make.

### Reproducible by construction

- **One snapshot per run.** When a run is created, the control API asks the gateway for the
  project's routing snapshot (`POST /internal/v1/lab/snapshot`): catalog, rate cards,
  latency priors, reliability, observed output lengths, quality results, open circuits,
  budgets. It is stored with the run as a `RoutingSnapshotDocument` and its SHA-256 digest.
  Every decision in the run is `adaptive_router.decide()` over that document, so a decision
  uses only what was known when it was made (15.2).
- **Pinned inputs.** Policies are pinned to published versions (`name@version`, with their
  document hashes); baselines (`cheapest`, `fastest`, `priority`, `fixed`) are derived from
  the first compared policy's document with only the strategy changed, so they share its
  hard constraints (identical eligibility). Workloads are versioned files with a digest; a
  run whose workload file changed since creation fails with `WORKLOAD_CHANGED`.
- **Seeded draws without shared state.** Simulated draws come from SHA-256 of (seed,
  purpose, sample, deployment, attempt), where a sample is one case in one repetition. A
  sample's draw for a deployment is the same whichever policy chose it (common random
  numbers): two policies that choose the same deployment for a sample get the same simulated
  outcome, and differences between policies are differences in choice, not luck.
- **Digests.** A run stores a results digest (every row, sorted) and a decisions digest (the
  selections only). A rerun (`POST .../rerun`) reuses the stored snapshot, policies, samples
  and seed: a simulated or replayed rerun reproduces the results digest; a live rerun
  reproduces the decisions digest, and its measurements differ from run to run, which the
  report says.
- **Variability.** With more than one repetition, each policy's summary also gives every
  repetition's success rate and nearest-rank p50/p95, and the lowest and highest across them
  (15.2). Live calls are interleaved: sample by sample, every policy's call for one sample
  before the next, the policies in an order drawn from the seed for each sample, so drift in
  provider conditions during a run does not pass for a difference between policies.

### The Lab worker, off the hot path

Runs are rows in PostgreSQL (`benchmark_runs`, `evaluation_runs`), executed by a separate
`lab-worker` process (`python -m app.lab.worker`, the control API's image; section 17.1's
`worker`). It claims the oldest queued run with `FOR UPDATE SKIP LOCKED`, keeps a heartbeat
on the row while it runs, and a run whose heartbeat stops is marked failed with
`WORKER_LOST` (never resumed half-way, so a report never mixes two snapshots of execution).
The container has a health check (`--check` reads a heartbeat file), runs as non-root with
`cap_drop: [ALL]` and is pinned like the other images. The gateway serves only short
internal calls; a benchmark never holds a gateway worker for its duration.

### Live calls: through the gateway, to the operator's Lab list only

A live call is never made by the control plane. The worker sends the stored decision's
aliases to the gateway (`POST /internal/v1/lab/execute`, the internal bearer token), which:

1. re-checks that each alias still resolves to the deployment the decision chose
   (`CATALOG_CHANGED`) and that its host is on **`LAB_LIVE_ALLOWED_HOSTS`**
   (`LIVE_HOST_NOT_ALLOWED`); the default is `mock-llm`, so out of the box Lab can call
   nothing that costs money;
2. applies the policy to live state (circuits, budgets, gates) and never loosens a hard
   constraint to make a call;
3. runs the same attempt plan as an application request: admission, breakers, budget
   reservation, retries and fallback before the first byte, metering. The ledger row has
   `origin = 'lab'`, no key, and the trace id (`req_...`) the Lab row links to.

A live benchmark needs `lab.run_live` (owners and administrators), `confirm_billable: true`
and a `max_spend_usd` at least the run's estimated upper bound, computed from the same plan
the worker follows. The worker stops before a call that could cross the limit
(`SPEND_LIMIT_REACHED`). Adding a paid provider's host to `LAB_LIVE_ALLOWED_HOSTS` is the
operator's explicit spend and privacy approval; Phase 6 adds none.

The playground is a single live call by the same path (`lab.run`), returned to the browser
once and stored nowhere (ADR 0031).

### Permissions

| Permission | Roles | Allows |
|---|---|---|
| `lab.read` | owner, admin, engineer, analyst | workloads, runs, reports, results, exports, evaluation sets' metadata and results |
| `lab.run` | owner, admin, engineer | simulated and replayed runs, reruns of those, the playground |
| `lab.run_live` | owner, admin | live runs and their reruns |
| `evaluations.manage` | owner, admin | create, version and purge evaluation sets; start evaluation runs |

Every route derives the organization from the project, run or set it names: another
organization's gets `404`, a member without the permission `403`. Requesting a run, a rerun
or an evaluation run, versioning or purging a set, and recording a quality result each write
an audit event (identifiers and versions only).

## Where this differs from SPEC.md

| SPEC.md | Built | Why |
|---|---|---|
| 11: `POST /api/v1/lab/benchmarks`, `GET /api/v1/lab/benchmarks` | `POST/GET /api/v1/projects/{project_id}/lab/benchmarks` | A run belongs to a project; the project in the path is the authorization anchor (ADR 0022). Single runs keep `/api/v1/lab/benchmarks/{run_id}` |
| 11: `POST /api/v1/lab/compare-policies` | a benchmark with up to four policies and four baselines | Comparison is what a benchmark is; a second route would be a second way to compute the same report |
| 11: `POST /api/v1/lab/evaluate-policy` | a benchmark with one policy; quality evidence comes from evaluation runs (`POST /api/v1/evaluation-sets/{id}/runs`) | "Evaluate" means two things in the spec: a policy's cost/latency/reliability on a workload (a benchmark) and a deployment's quality on a labelled set (an evaluation run). They have different permissions and spend |
| 12: `benchmark_runs`, `benchmark_results` | as specified, plus `evaluation_items`, `evaluation_runs`, `evaluation_run_items` | Section 12 asks that example items be stored separately and encrypted; runs need their own state |
| 15.1 performance suite | not in Lab | Gateway load and failure tests are operational (Phase 7 hardening), not tenant experiments |
| 15.1 quality suite beyond deterministic scoring | not built | Rubric, human or LLM-judged scoring is Phase 8 (section 19); the MVP gate uses exact match, field match and schema validity only (15.3) |

## Consequences

- A report can be repeated by anyone with `lab.read` and checked against its digests; the
  smoke test proves the report equals the stored rows in PostgreSQL.
- Simulated numbers are only as good as the declared priors in the catalog; the report says
  so in its caveats and never calls them measurements or savings.
- Lab calls appear in Insights with `origin = lab`, are filterable, and are charged to the
  project's budgets like any other spend.
- The worker is a single process per deployment by default; more can run side by side
  (`SKIP LOCKED`), but a run is never split across workers.
