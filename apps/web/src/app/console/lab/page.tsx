import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { startBenchmark } from "@/app/console/actions/lab";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { LiveRefresh } from "@/components/client/live-refresh";
import { KindBadge, RunStatusBadge } from "@/components/lab";
import {
  Denied,
  EmptyState,
  Field,
  Mono,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
  Tag,
} from "@/components/ui";
import type {
  AliasList,
  BenchmarkList,
  BenchmarkOut,
  PolicyList,
  WorkloadList,
} from "@/lib/control-api.types";
import { attempt, call, currentTime, requireProjectContext } from "@/lib/dal";
import { formatTimestamp, formatUsd, shortId } from "@/lib/format";
import { BASELINES, inProgress, KIND_EXPLANATIONS } from "@/lib/lab";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Lab benchmarks" };

function RunRow({ run }: { run: BenchmarkOut }) {
  return (
    <tr>
      <td>
        <Link href={`/console/lab/runs/${run.id}`}>{run.name}</Link>
        <span className="row-sub">
          {run.rerun_of ? `rerun of ${shortId(run.rerun_of)} · ` : ""}
          {shortId(run.id)}
        </span>
      </td>
      <td>
        <KindBadge kind={run.kind} />
      </td>
      <td>
        <RunStatusBadge status={run.status} />
        {run.error_code ? (
          <span className="row-sub">
            <Mono>{run.error_code}</Mono>
          </span>
        ) : null}
      </td>
      <td>{run.policies.map((policy) => policy.label).join(", ")}</td>
      <td className="num">{run.sample_size}</td>
      <td className="num">{run.seed}</td>
      <td className="num">
        {run.kind === "live"
          ? `${run.spent_uncertain ? "≤ " : ""}${formatUsd(run.spent_usd)}`
          : "none (calls nothing)"}
      </td>
      <td>{formatTimestamp(run.created_at)}</td>
    </tr>
  );
}

async function Benchmarks() {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.labRead)) return <Denied what="see Lab" />;
  const projectPath = `/api/v1/projects/${context.project.id}`;
  const canRun = context.can(PERMISSIONS.labRun);
  const canRunLive = context.can(PERMISSIONS.labRunLive);
  const now = await currentTime();

  const [runs, workloads, policies, aliases] = await Promise.all([
    attempt(() =>
      call<BenchmarkList>(context.session, `${projectPath}/lab/benchmarks`, {
        query: { limit: 50 },
      }),
    ),
    attempt(() =>
      call<WorkloadList>(context.session, `${projectPath}/lab/workloads`, {
        query: { limit: 100 },
      }),
    ),
    canRun && context.can(PERMISSIONS.policiesRead)
      ? attempt(() =>
          call<PolicyList>(context.session, `${projectPath}/policies`),
        )
      : Promise.resolve(null),
    canRun
      ? attempt(() =>
          call<AliasList>(context.session, `${projectPath}/aliases`),
        )
      : Promise.resolve(null),
  ]);
  if (!runs.ok) return <Problem error={runs.error} />;
  if (!workloads.ok) return <Problem error={workloads.error} />;
  const published =
    policies?.ok === true
      ? policies.value.data.filter((policy) => policy.active_version !== null)
      : [];
  const aliasNames =
    aliases?.ok === true ? aliases.value.data.map((alias) => alias.alias) : [];
  const busy = runs.value.data.some((run) => inProgress(run.status));

  return (
    <>
      {busy ? (
        <LiveRefresh
          intervalSeconds={5}
          readAt={formatTimestamp(now.toISOString())}
        />
      ) : null}

      {canRun ? (
        <Panel
          title="Start a benchmark"
          description="Compares routing policies on the same samples. The routing snapshot (catalog, prices, priors, quality evidence) is captured now and stored with the run, so the report and any rerun use the same inputs. The Lab worker runs it, off the gateway's request path."
        >
          {published.length === 0 ? (
            <EmptyState title="No published policies">
              Publish and activate a routing policy for{" "}
              <strong>{context.project.name}</strong> on the{" "}
              <Link href="/console/policies">Policies</Link> page first.
            </EmptyState>
          ) : (
            <ActionForm action={startBenchmark} className="form">
              <Field label="How it is measured" htmlFor="lab-kind">
                <select id="lab-kind" name="kind" defaultValue="simulated">
                  <option value="simulated">Simulated (calls nothing)</option>
                  <option value="replayed">
                    Replayed from recorded traffic (calls nothing)
                  </option>
                  {canRunLive ? (
                    <option value="live">
                      Live measured (calls models, may be billed)
                    </option>
                  ) : null}
                </select>
              </Field>
              <ul className="muted">
                <li>
                  <strong>Simulated:</strong> {KIND_EXPLANATIONS.simulated}
                </li>
                <li>
                  <strong>Replayed:</strong> {KIND_EXPLANATIONS.replayed}
                </li>
                <li>
                  <strong>Live measured:</strong> {KIND_EXPLANATIONS.live}
                  {canRunLive
                    ? ""
                    : " Owners and administrators can start one."}
                </li>
              </ul>
              <Field label="Name" htmlFor="lab-name">
                <input
                  id="lab-name"
                  name="name"
                  required
                  maxLength={100}
                  autoComplete="off"
                />
              </Field>
              <fieldset className="field">
                <legend>Policies to compare (their active versions)</legend>
                <div className="check-list">
                  {published.map((policy, index) => (
                    <label key={policy.name} className="check">
                      <input
                        type="checkbox"
                        name="policy"
                        value={`${policy.name}@${policy.active_version}`}
                        defaultChecked={index === 0}
                      />
                      {policy.name} v{policy.active_version}
                    </label>
                  ))}
                </div>
              </fieldset>
              <fieldset className="field">
                <legend>
                  Baselines: the first policy&apos;s pool and hard constraints,
                  another strategy
                </legend>
                <div className="check-list">
                  {BASELINES.map(([strategy, label]) => (
                    <label key={strategy} className="check">
                      <input type="checkbox" name={`baseline_${strategy}`} />
                      {label}
                    </label>
                  ))}
                </div>
              </fieldset>
              <Field
                label="Alias for the one-alias baseline"
                htmlFor="lab-fixed-alias"
              >
                <select
                  id="lab-fixed-alias"
                  name="baseline_fixed_alias"
                  defaultValue=""
                >
                  <option value="">(none)</option>
                  {aliasNames.map((alias) => (
                    <option key={alias} value={alias}>
                      {alias}
                    </option>
                  ))}
                </select>
              </Field>
              <Field
                label="Workload (simulated and live)"
                htmlFor="lab-workload"
              >
                <select id="lab-workload" name="workload">
                  {workloads.value.data.map((workload) => (
                    <option
                      key={`${workload.name}@${workload.version}`}
                      value={`${workload.name}@${workload.version}`}
                    >
                      {workload.name} v{workload.version} (
                      {workload.samples_per_repetition} samples
                      {workload.synthetic ? ", synthetic" : ""})
                    </option>
                  ))}
                </select>
              </Field>
              <div className="form-inline">
                <Field
                  label="Replay window start (UTC)"
                  htmlFor="lab-window-start"
                >
                  <input
                    id="lab-window-start"
                    name="window_start"
                    type="datetime-local"
                  />
                </Field>
                <Field label="Replay window end (UTC)" htmlFor="lab-window-end">
                  <input
                    id="lab-window-end"
                    name="window_end"
                    type="datetime-local"
                  />
                </Field>
              </div>
              <div className="form-inline">
                <Field
                  label="Seed"
                  htmlFor="lab-seed"
                  hint="Empty: chosen for you and recorded. The same seed gives the same simulation."
                >
                  <input
                    id="lab-seed"
                    name="seed"
                    inputMode="numeric"
                    autoComplete="off"
                  />
                </Field>
                <Field label="Repetitions" htmlFor="lab-repetitions">
                  <input
                    id="lab-repetitions"
                    name="repetitions"
                    inputMode="numeric"
                    defaultValue="1"
                    autoComplete="off"
                  />
                </Field>
              </div>
              {canRunLive ? (
                <fieldset className="field">
                  <legend>Live runs only</legend>
                  <Field
                    label="Spending limit (US$)"
                    htmlFor="lab-max-spend"
                    hint="Must cover the run's estimated upper bound. The worker stops the run at this limit."
                  >
                    <input
                      id="lab-max-spend"
                      name="max_spend_usd"
                      inputMode="decimal"
                      autoComplete="off"
                    />
                  </Field>
                  <label className="check">
                    <input type="checkbox" name="confirm_billable" />I
                    understand a live run calls models through the gateway, is
                    charged to this project&apos;s budgets and may be billed by
                    the provider
                  </label>
                </fieldset>
              ) : null}
              <div className="btn-row">
                <SubmitButton pendingLabel="Queueing…">Start run</SubmitButton>
              </div>
            </ActionForm>
          )}
        </Panel>
      ) : null}

      <Panel
        title={`Runs for ${context.project.name}`}
        description="Every number in a run is labelled: simulated, replayed or live measured."
      >
        {runs.value.data.length === 0 ? (
          <EmptyState title="No data: no benchmark runs yet">
            {canRun
              ? "Start one above."
              : "An engineer, administrator or owner can start one."}
          </EmptyState>
        ) : (
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">Benchmark runs</caption>
              <thead>
                <tr>
                  <th scope="col">Run</th>
                  <th scope="col">Label</th>
                  <th scope="col">Status</th>
                  <th scope="col">Policies</th>
                  <th scope="col" className="num">
                    Samples
                  </th>
                  <th scope="col" className="num">
                    Seed
                  </th>
                  <th scope="col" className="num">
                    Spent
                  </th>
                  <th scope="col">Requested</th>
                </tr>
              </thead>
              <tbody>
                {runs.value.data.map((run) => (
                  <RunRow key={run.id} run={run} />
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      <Panel
        title="Fixture workloads"
        description="Built into this version of Tenax. Each case carries the shape of a request (task class, length, roles, streaming); simulations and replays use only that shape."
      >
        {workloads.value.data.length === 0 ? (
          <EmptyState title="No data: no workloads" />
        ) : (
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">Fixture workloads</caption>
              <thead>
                <tr>
                  <th scope="col">Workload</th>
                  <th scope="col">Task classes</th>
                  <th scope="col" className="num">
                    Cases
                  </th>
                  <th scope="col" className="num">
                    Samples per repetition
                  </th>
                  <th scope="col">Digest</th>
                </tr>
              </thead>
              <tbody>
                {workloads.value.data.map((workload) => (
                  <tr key={`${workload.name}@${workload.version}`}>
                    <td>
                      {workload.name} v{workload.version}{" "}
                      {workload.synthetic ? <Tag>synthetic</Tag> : null}
                      <span className="row-sub">{workload.description}</span>
                    </td>
                    <td>{workload.task_classes.join(", ")}</td>
                    <td className="num">{workload.cases}</td>
                    <td className="num">{workload.samples_per_repetition}</td>
                    <td>
                      <Mono>{workload.digest.slice(0, 12)}</Mono>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>
    </>
  );
}

export default function LabPage() {
  return (
    <>
      <PageHeader
        title="Lab: benchmarks"
        description={
          <>
            Compare routing policies on cost, latency, reliability and quality
            before they serve traffic. See also the{" "}
            <Link href="/console/lab/playground">playground</Link> and{" "}
            <Link href="/console/lab/evaluations">evaluation sets</Link>.
          </>
        }
      />
      <Suspense fallback={<TableSkeleton rows={6} />}>
        <Benchmarks />
      </Suspense>
    </>
  );
}
