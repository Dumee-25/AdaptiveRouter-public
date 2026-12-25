# Tenax Lab: benchmarks, replays, evaluation runs and the playground

Lab answers two questions with evidence: how would a routing policy trade cost, latency and
reliability on a workload, and is a deployment good enough at a task class to pass a quality
gate. Every number it shows says how it was obtained. The design is in
[ADR 0030](../adr/0030-lab-runs-and-reports.md), what Lab keeps in
[ADR 0031](../adr/0031-lab-evaluation-data.md), and the API in
[control-api.md](../api/control-api.md#endpoints).

## The three labels

| Label | Where the numbers come from | Use it for |
|---|---|---|
| **≈ Simulated** | The router's real decisions on the project's catalog as captured when the run was created; outcomes, latency and cost **drawn** from each deployment's declared latency prior, reliability and rate card, with a seed | Comparing policies before any traffic; nothing is called, nothing is billed |
| **↺ Replayed** | The project's recorded requests in a window (application traffic only). Where the policy chooses what was actually served, the recorded outcome (`measured`); where it chooses something else, a simulation (`estimated`) | "What if this policy had been serving last week?" |
| **● Live measured** | Calls made now, through the gateway, to deployments on the operator's Lab list | Real latency, success and cost; quality where the workload has expected answers |

A simulated or estimated number is a model's output, not a measurement and not a saving. The
report's **Caveats** say what each run can and cannot show; read them before quoting a number.

## Using it

| Task | Console | Needs |
|---|---|---|
| Compare policies on a workload | **Lab → Benchmarks**, *Start a benchmark* | `lab.run` (owner, admin, engineer) |
| A live benchmark | the same form, *Live measured* | `lab.run_live` (owner, admin), a confirmation and a spending limit |
| Read a report, export CSV or JSON, rerun | **Lab → Benchmarks**, then a run | `lab.read` (owner, admin, engineer, analyst) |
| Try one prompt under a policy | **Lab → Playground** | `lab.run` |
| Create, version or delete an evaluation set; run it | **Lab → Evaluation sets** | `evaluations.manage` (owner, admin) |
| See which requests Lab made | **Insights → Decision Explorer**, *Made by: Tenax Lab* | `traces.read` |

**A benchmark** compares up to four published policy versions and up to four baselines:
*cheapest*, *fastest*, *priority* and *fixed* (one alias). A baseline is the first policy's
document with only its strategy changed, so it has the same hard constraints and the same
eligible deployments: the comparison is fair by construction (SPEC.md 15.2). Choose a
workload (simulated and live) or a window (replayed), a seed (empty: one is drawn and
recorded) and repetitions.

**Workloads** are versioned synthetic files in the repository
(`services/control_api/app/lab/workloads/`): `support-mix` (classification, summaries,
streamed answers, extraction), `intent-classification` (labelled tickets, so a live run
also measures quality) and `intent-held-out` (80 labelled tickets that no evaluation set
contains, to compare policies on). A changed workload is a new version; a run refuses to start if the
file it was created with has changed.

**The report** gives, per policy: samples and outcomes, success rate (a refusal counts against
the policy), nearest-rank p50/p95 latency and time to first byte with their sample counts,
fallback rate, mean attempts, cost split into calculated and upper bound (`≤`), quality where
measured, which deployments were chosen and which served, and with repetitions, each
repetition and the range between them. Then the inputs needed to repeat it: workload and
digest, seed, window, snapshot digest and capture time, each policy's version, hash, strategy
and hard constraints, every deployment's capability version, rate card and priors.

**Reproducing a run.** *Rerun* uses the stored snapshot, policies, samples and seed. A
simulated or replayed rerun has the same *results digest*; a live rerun has the same
*decisions digest* (its measurements are new). The digests are on the run page and in the
JSON export.

**Exports.** CSV has one line per result, with the run's label in the first column of every
line; cells that a spreadsheet would read as a formula are quoted. JSON has the run's inputs
and every result. Both are downloaded through the console's own server.

## Is it better?

A **live** run with more than one policy, or with a quality-gated one, has a section of its
own, *Is it better?* ([ADR 0049](../adr/0049-showing-that-a-policy-is-better.md)). It compares
each policy with the **first** one you listed, case by case. Simulated and replayed runs have
none: their outcomes are not measurements of both policies.

| It shows | Read it as |
|---|---|
| Difference in correct answers, in points, with its 95% interval | How the gap could come out on other cases *like these* |
| **▲ Higher / ▼ Lower** | Shown: the interval excludes zero and the exact test agrees |
| **? No difference shown** | These cases cannot tell the policies apart. It does not mean they are equal |
| **Improvement shown** | Higher, on held-out cases, with every hard constraint at least as strict |
| Cases it broke, cases it fixed, results per task class | The failure analysis. Open a broken case's trace before you switch |
| Quality priors against these cases | Whether the pass rate a gate acts on holds for cases it was not measured on |

Three rules worth knowing:

- **Cases must be held out.** Cases whose wording is in an evaluation set behind the policies'
  gates are left out and counted. If the set's items were deleted this cannot be checked, and no
  improvement is claimed. Paraphrases are not detected.
- **A refusal counts as wrong**, so a policy cannot improve by declining the hard cases.
- **Repetitions do not add cases.** To narrow the interval, add different cases.

Try it: a live benchmark on `intent-held-out` with `labels-cheapest` first and `quality-gated`
second, after an evaluation run of `support-intents`. On the mock the gated policy is right on 46
of 80 tickets instead of 35. It also shows that the evidence behind its gate does not hold: the
labeler that scored 24 out of 24 on the evaluation set is right on 57.5% of the held-out
tickets. Both labelers are keyword rules, so this shows the method, not that any model is good.

## Live calls and spend

Lab calls only deployments whose upstream host is on the gateway's
`LAB_LIVE_ALLOWED_HOSTS` (and on `UPSTREAM_ALLOWED_HOSTS`). Compose sets it to `mock-llm`, so
out of the box Lab calls nothing that costs money. **Adding a paid provider's host is a
spending and privacy decision**: the prompts of the workload or evaluation set go to that
provider, which may keep them (SPEC.md 13).

Every Lab call goes through the gateway like an application's: circuit breakers, rate caps,
budget reservations, retries and fallback before the first byte, metering. It is a request in
the ledger with `origin = lab`, charged to the project's budgets and shown in Insights. A live
benchmark or evaluation run also has its own limit: it is refused unless the limit covers the
run's estimated upper bound, and the worker stops before any call that could cross it
(`SPEND_LIMIT_REACHED`).

## Evaluation sets and quality gates

A quality gate in a policy names an evaluation set, a minimum pass rate and a minimum number of
samples. A deployment is eligible for the gated task class only with a result for the set's
**current version** that meets both (SPEC.md 7.8). An evaluation run produces those results.

1. **Create the set** (*Lab → Evaluation sets*): a task class, a scoring method (exact match,
   field match or schema validity), optionally instructions (the system message), a pass bar,
   a minimum sample count and a maximum answer length, and the items as JSON lines:

   ```json
   {"input": "I was charged twice this month.", "expected": "billing"}
   {"input": "I cannot sign in to my account.", "expected": "account"}
   ```

   Tick *synthetic* if the examples were written for testing. The items are sealed as they
   arrive and are never shown again (ADR 0031).
2. **Run it** on the set's page: choose deployments (each must be on the Lab list and have a
   price), set a spending limit and confirm. Each item is sent once to each deployment, scored,
   and a result recorded per deployment with an audit event.
3. **Read the result**: pass rate by deployment, against the bar, with sample and error
   counts. From then on every policy whose gate names the set judges those deployments by it.
4. **Change the items** by uploading a new version. Earlier results stop counting, so a gated
   policy admits nobody for that task class until a new run records results (or warns, if
   its gate says `missing_evaluation: warn`).
5. **Delete the items** when they are no longer needed; the results stay.

The development stack seeds a synthetic set, `support-intents` (24 support tickets), the two
mock labelers `mock-labeler` (keyword rules, always right on this set) and
`mock-labeler-noisy` (cheaper, wrong for about a quarter of inputs), and a policy,
`quality-gated`, that requires a 0.90 pass rate on 20 samples for `classify`. To see a gate
change what is eligible:

```powershell
curl.exe -s http://127.0.0.1:18080/v1/chat/completions `
  -H "Authorization: Bearer tx_test_dev_only_key_for_local_use_0000000000000000000" `
  -H "x-tenax-policy: quality-gated" -H "Content-Type: application/json" `
  -d '{\"model\": \"tenax/classify\", \"messages\": [{\"role\": \"user\", \"content\": \"I was charged twice.\"}]}'
```

Before any run the answer is `NO_ELIGIBLE_DEPLOYMENT` (`QUALITY_EVALUATION_MISSING`). Run the
set on both labelers in the console, send the request again, and open its trace: the cheaper
`mock-labeler-noisy` is refused with `QUALITY_GATE_FAILED` and `mock-labeler` serves it. The
smoke test does exactly this against real PostgreSQL.

## The playground

One prompt, routed under a policy you choose (or the project's default), optionally sent to
one alias under that policy's constraints. It shows the router's choice and reasons, the
candidates, the outcome, tokens, time to first byte, duration, cost and a link to the trace.
The answer is shown once and kept nowhere: not by the console, the control API or the gateway.

## The worker

Runs are executed by the `lab-worker` service (`python -m app.lab.worker`), never by the
gateway or the control API's request handlers. It takes the oldest queued run, keeps a
heartbeat on it, and writes the report when it finishes. Its health check reads a heartbeat
file it touches every loop. Configuration is in
[environment.md](environment.md#lab-worker).

```powershell
docker compose logs lab-worker
docker compose ps lab-worker
```

Several workers may run side by side; they never take the same run.

## When a run fails

The run page shows a code, never content.

| Code | Means | Do |
|---|---|---|
| `WORKER_LOST` | The worker stopped (restart, crash) while the run was going | Rerun it; runs are not resumed half-way |
| `SPEND_LIMIT_REACHED` | The next call could have crossed the run's limit | Rerun with a higher limit, or fewer repetitions |
| `WORKLOAD_CHANGED` | The workload file differs from the one the run was created with | Start a new run on the new version |
| `POLICY_INVALID` | A stored policy version cannot be applied | Check the policy; publish a fixed version |
| `NO_SAMPLES` | The run has nothing to evaluate | Check the window or workload |
| `LAB_DATA_KEYS_MISSING` | The worker has no key to open evaluation items | Set `LAB_DATA_PRIVATE_KEYS` on the worker |
| `ITEMS_UNAVAILABLE`, `ITEMS_UNREADABLE` | The set's items were deleted, or cannot be opened with the worker's keys | Upload a new version; check key rotation |
| `CATALOG_CHANGED` (a result's error) | An alias no longer points at the deployment the snapshot had | Rerun on a fresh snapshot (start a new run) |
| `LIVE_HOST_NOT_ALLOWED` (a result's error) | The deployment's host is not on `LAB_LIVE_ALLOWED_HOSTS` | Expected for paid providers unless the operator approved them |

Creating a run answers `503` when the gateway cannot be reached: the snapshot comes from the
gateway, and a run is never created without one.
