import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Suspense } from "react";

import { rerunBenchmark } from "@/app/console/actions/lab";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { LiveRefresh } from "@/components/client/live-refresh";
import { TraceLink } from "@/components/insights";
import { LabComparison } from "@/components/lab-comparison";
import { SpendBars } from "@/components/insights-charts";
import {
  KindBadge,
  LatencyBars,
  MetricBars,
  RunStatusBadge,
} from "@/components/lab";
import {
  Badge,
  Denied,
  EmptyState,
  Facts,
  Mono,
  Notice,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { BenchmarkDetail, ResultList } from "@/lib/control-api.types";
import { attempt, call, currentTime, requireConsoleContext } from "@/lib/dal";
import {
  formatDuration,
  formatTimestamp,
  formatUsd,
  shortId,
} from "@/lib/format";
import {
  inProgress,
  kindLabel,
  measurementText,
  outcomeLabel,
  ratePercent,
  readReport,
  type LabReport,
  type ReportPolicy,
} from "@/lib/lab";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Lab run" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

function counts(record: Record<string, number>): string {
  const entries = Object.entries(record);
  if (entries.length === 0) return "none";
  return entries.map(([name, count]) => `${name} ${count}`).join(", ");
}

function SummaryTable({
  policies,
  label,
}: {
  policies: ReportPolicy[];
  label: string;
}) {
  return (
    <div className="table-wrap">
      <table className="data">
        <caption>
          Per policy ({label}). Success rate counts refusals (no eligible
          deployment) against a policy; unknown outcomes are left out. With more
          than one repetition, the range is the lowest and highest repetition.
        </caption>
        <thead>
          <tr>
            <th scope="col">Policy</th>
            <th scope="col" className="num">
              Samples
            </th>
            <th scope="col" className="num">
              Success
            </th>
            <th scope="col" className="num">
              Latency p50 / p95
            </th>
            <th scope="col" className="num">
              First byte p50 / p95
            </th>
            <th scope="col" className="num">
              Fallback rate
            </th>
            <th scope="col" className="num">
              Mean attempts
            </th>
            <th scope="col" className="num">
              Cost (calculated + upper bound)
            </th>
            <th scope="col" className="num">
              Per success
            </th>
            <th scope="col" className="num">
              Quality
            </th>
          </tr>
        </thead>
        <tbody>
          {policies.map((policy) => {
            const s = policy.summary;
            return (
              <tr key={policy.key}>
                <th scope="row">
                  {policy.label}
                  <span className="row-sub">
                    {policy.kind === "baseline" ? "baseline · " : ""}
                    {policy.strategy ?? ""}
                  </span>
                </th>
                <td className="num">
                  {s.samples}
                  <span className="row-sub">{counts(s.outcomes)}</span>
                </td>
                <td className="num">
                  {ratePercent(s.success_rate)}
                  {s.repetitions?.spread.success_rate ? (
                    <span className="row-sub">
                      range {ratePercent(s.repetitions.spread.success_rate.min)}
                      –{ratePercent(s.repetitions.spread.success_rate.max)}
                    </span>
                  ) : null}
                </td>
                <td className="num">
                  {s.latency_ms.samples === 0
                    ? "no data"
                    : `${formatDuration(s.latency_ms.p50)} / ${formatDuration(s.latency_ms.p95)}`}
                  <span className="row-sub">n={s.latency_ms.samples}</span>
                  {s.repetitions?.spread.p50_ms ? (
                    <span className="row-sub">
                      p50 range{" "}
                      {formatDuration(Number(s.repetitions.spread.p50_ms.min))}–
                      {formatDuration(Number(s.repetitions.spread.p50_ms.max))}{" "}
                      over {s.repetitions.runs.length} repetitions
                    </span>
                  ) : null}
                </td>
                <td className="num">
                  {s.ttfb_ms.samples === 0
                    ? "no data"
                    : `${formatDuration(s.ttfb_ms.p50)} / ${formatDuration(s.ttfb_ms.p95)}`}
                  <span className="row-sub">n={s.ttfb_ms.samples}</span>
                </td>
                <td className="num">{ratePercent(s.fallback_rate)}</td>
                <td className="num">{s.mean_attempts ?? "no data"}</td>
                <td className="num">
                  {formatUsd(s.cost.calculated_usd)}
                  {s.cost.uncertain
                    ? ` + ≤ ${formatUsd(s.cost.upper_bound_usd)} (uncertain)`
                    : ""}
                </td>
                <td className="num">
                  {s.cost.mean_per_success_usd === null
                    ? "no data"
                    : `${s.cost.uncertain ? "≤ " : ""}${formatUsd(s.cost.mean_per_success_usd)}`}
                </td>
                <td className="num">
                  {s.quality === null
                    ? "not measured"
                    : `${ratePercent(s.quality.pass_rate)} (${s.quality.passed}/${s.quality.samples})`}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Charts({ report }: { report: LabReport }) {
  const label = kindLabel(report.kind).text.toLowerCase();
  const policies = report.policies;
  return (
    <Panel
      title="Trade-offs"
      description={`Each chart compares the policies of this run, on the same samples. ${label === "simulated" ? "Simulated from declared priors: not measurements." : label === "replayed" ? "Measured only where a policy chose what really served; the rest are estimates." : "Measured on real calls through the gateway."}`}
    >
      <MetricBars
        caption={`Success rate (${label})`}
        max={1}
        bars={policies.map((policy) => ({
          key: policy.key,
          label: policy.label,
          value:
            policy.summary.success_rate === null
              ? null
              : Number(policy.summary.success_rate),
          text: ratePercent(policy.summary.success_rate),
        }))}
      />
      <LatencyBars
        caption={`Latency of successful samples (${label})`}
        bars={policies.map((policy) => ({
          key: policy.key,
          label: policy.label,
          p50: policy.summary.latency_ms.p50,
          p95: policy.summary.latency_ms.p95,
          samples: policy.summary.latency_ms.samples,
        }))}
      />
      <figure className="chart">
        <figcaption className="muted">
          Total cost over the run ({label}); “≤” marks an upper bound charged
          where usage was not reported
        </figcaption>
        <SpendBars
          rows={policies.map((policy) => ({
            key: policy.key,
            label: policy.label,
            calculated: policy.summary.cost.calculated_usd,
            upperBound: policy.summary.cost.upper_bound_usd,
            total: String(
              Number(policy.summary.cost.calculated_usd) +
                Number(policy.summary.cost.upper_bound_usd),
            ),
          }))}
        />
      </figure>
      <details className="table-toggle" open>
        <summary>The same numbers as a table</summary>
        <SummaryTable policies={policies} label={label} />
      </details>
    </Panel>
  );
}

function Inputs({
  run,
  report,
}: {
  run: BenchmarkDetail;
  report: LabReport | null;
}) {
  const workload = run.workload as {
    name?: string;
    version?: number;
    digest?: string;
  } | null;
  return (
    <Panel
      title="What this run used"
      description="Everything needed to repeat it. A rerun uses the same snapshot, policy versions, samples and seed."
    >
      <Facts
        items={[
          ["Label", <KindBadge key="k" kind={run.kind} />],
          [
            "Workload",
            workload
              ? `${workload.name ?? "?"} v${workload.version ?? "?"}`
              : "recorded traffic",
          ],
          [
            "Workload digest",
            workload?.digest ? <Mono>{workload.digest}</Mono> : "—",
          ],
          [
            "Window (UTC)",
            run.window
              ? `${formatTimestamp(run.window.start)} to ${formatTimestamp(run.window.end)}`
              : "—",
          ],
          ["Seed", String(run.seed)],
          ["Repetitions", String(run.repetitions)],
          ["Sample size", String(run.sample_size)],
          [
            "Snapshot",
            <>
              <Mono>{run.snapshot_digest.slice(0, 16)}</Mono>, captured{" "}
              {formatTimestamp(run.snapshot_captured_at)}
            </>,
          ],
          [
            "Results digest",
            run.results_digest ? <Mono>{run.results_digest}</Mono> : "—",
          ],
          [
            "Decisions digest",
            run.decisions_digest ? <Mono>{run.decisions_digest}</Mono> : "—",
          ],
          ["Reproducible", report?.reproducibility ?? "—"],
          [
            "Spent",
            run.kind === "live"
              ? `${run.spent_uncertain ? "≤ " : ""}${formatUsd(run.spent_usd)} of at most ${formatUsd(run.max_spend_usd)}`
              : "nothing (no calls)",
          ],
        ]}
      />
      <div className="table-wrap">
        <table className="data">
          <caption>Policies compared, with their hard constraints</caption>
          <thead>
            <tr>
              <th scope="col">Policy</th>
              <th scope="col">Strategy</th>
              <th scope="col">Pool</th>
              <th scope="col">Eligibility (hard constraints)</th>
              <th scope="col">Attempts</th>
            </tr>
          </thead>
          <tbody>
            {(report?.policies ?? []).map((policy) => (
              <tr key={policy.key}>
                <th scope="row">
                  {policy.label}
                  <span className="row-sub">
                    {policy.kind === "baseline"
                      ? "baseline (derived)"
                      : `published v${policy.version ?? "?"}`}
                  </span>
                </th>
                <td>{policy.strategy ?? "—"}</td>
                <td>{(policy.allowed_model_aliases ?? []).join(", ")}</td>
                <td>
                  <Mono>{JSON.stringify(policy.eligibility)}</Mono>
                </td>
                <td>
                  <Mono>{JSON.stringify(policy.attempts)}</Mono>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {report ? (
        <div className="table-wrap">
          <table className="data">
            <caption>
              Deployments in the snapshot: versions, prices and priors the run
              decided from
            </caption>
            <thead>
              <tr>
                <th scope="col">Alias</th>
                <th scope="col">Deployment</th>
                <th scope="col" className="num">
                  Capability version
                </th>
                <th scope="col">Price per million (in / out)</th>
                <th scope="col">Latency prior</th>
                <th scope="col" className="num">
                  Reliability prior
                </th>
              </tr>
            </thead>
            <tbody>
              {report.snapshot.deployments.map((deployment) => (
                <tr key={deployment.alias}>
                  <th scope="row">{deployment.alias}</th>
                  <td>
                    {deployment.deployment_name ?? "—"}
                    <span className="row-sub">
                      {deployment.provider} · {deployment.model_id ?? "?"}
                    </span>
                  </td>
                  <td className="num">{deployment.capability_version}</td>
                  <td>
                    {deployment.rate_card
                      ? `${formatUsd(deployment.rate_card.input_per_million_usd)} / ${formatUsd(deployment.rate_card.output_per_million_usd)} (${deployment.rate_card.verified ? "verified" : "declared, not verified"})`
                      : "no price"}
                  </td>
                  <td>
                    {deployment.latency_prior
                      ? `${deployment.latency_prior.ttfb_ms} ms + ${deployment.latency_prior.ms_per_output_token} ms/token (${deployment.latency_prior.verified ? "verified" : "declared"})`
                      : "none"}
                  </td>
                  <td className="num">
                    {deployment.reliability === null
                      ? "none"
                      : deployment.reliability}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
    </Panel>
  );
}

async function Results({
  run,
  canTrace,
}: {
  run: BenchmarkDetail;
  canTrace: boolean;
}) {
  const context = await requireConsoleContext();
  const result = await attempt(() =>
    call<ResultList>(
      context.session,
      `/api/v1/lab/benchmarks/${run.id}/results`,
      { query: { limit: 100 } },
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const rows = result.value;
  return (
    <Panel
      title="Result rows"
      description={`The first ${rows.data.length} of ${rows.total}; every row is in the exports. Each row says whether it is simulated, measured or estimated.`}
    >
      <div className="table-wrap">
        <table className="data">
          <caption className="sr-only">Result rows</caption>
          <thead>
            <tr>
              <th scope="col">Policy</th>
              <th scope="col" className="num">
                Sample
              </th>
              <th scope="col">Case</th>
              <th scope="col">Chose</th>
              <th scope="col">Outcome</th>
              <th scope="col">Served</th>
              <th scope="col" className="num">
                Latency
              </th>
              <th scope="col" className="num">
                Cost
              </th>
              <th scope="col">How known</th>
              <th scope="col">Trace</th>
            </tr>
          </thead>
          <tbody>
            {rows.data.map((row) => (
              <tr key={`${row.policy_key}-${row.sample}`}>
                <td>{row.policy_key}</td>
                <td className="num">{row.sample}</td>
                <td>
                  <Mono>{row.case_id}</Mono>
                  <span className="row-sub">{row.task_class}</span>
                </td>
                <td>
                  {row.selected_alias ?? "—"}
                  <span className="row-sub">{row.selection_reason ?? ""}</span>
                </td>
                <td>
                  <Badge presentation={outcomeLabel(row.outcome)} />
                  {row.error_code ? (
                    <span className="row-sub">
                      <Mono>{row.error_code}</Mono>
                    </span>
                  ) : null}
                </td>
                <td>
                  {row.served_alias ?? "—"}
                  {row.fallback ? (
                    <span className="row-sub">after fallback</span>
                  ) : null}
                </td>
                <td className="num">{formatDuration(row.latency_ms)}</td>
                <td className="num">
                  {row.cost_usd === null
                    ? "—"
                    : `${row.cost_uncertain ? "≤ " : ""}${formatUsd(row.cost_usd)}`}
                </td>
                <td>{measurementText(row.measurement)}</td>
                <td>
                  {row.request_id && canTrace ? (
                    <TraceLink requestId={row.request_id} />
                  ) : (
                    "—"
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Panel>
  );
}

async function Run({
  params,
}: {
  params: PageProps<"/console/lab/runs/[id]">["params"];
}) {
  const { id } = await params;
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.labRead)) return <Denied what="see Lab" />;
  if (!UUID.test(id)) notFound();
  const now = await currentTime();
  const result = await attempt(() =>
    call<BenchmarkDetail>(context.session, `/api/v1/lab/benchmarks/${id}`),
  );
  if (!result.ok) {
    if (result.error.status === 404) notFound();
    return <Problem error={result.error} />;
  }
  const run = result.value;
  const report = readReport(run.report);
  const label = kindLabel(run.kind);
  const canRerun =
    context.can(PERMISSIONS.labRun) &&
    (run.kind !== "live" || context.can(PERMISSIONS.labRunLive));

  return (
    <>
      <Panel
        title={run.name}
        description={`${label.text}. ${run.policies.map((p) => p.label).join(" vs ")}.`}
        actions={
          run.status === "succeeded" ? (
            <div className="btn-row">
              <a
                className="btn btn-secondary"
                href={`/console/lab/runs/${run.id}/export?format=csv`}
              >
                Export CSV
              </a>
              <a
                className="btn btn-secondary"
                href={`/console/lab/runs/${run.id}/export?format=json`}
              >
                Export JSON
              </a>
            </div>
          ) : null
        }
      >
        <Facts
          items={[
            ["Status", <RunStatusBadge key="s" status={run.status} />],
            ["Label", <KindBadge key="k" kind={run.kind} />],
            ["Requested", formatTimestamp(run.created_at)],
            ["Finished", formatTimestamp(run.finished_at)],
            ...(run.rerun_of
              ? ([
                  [
                    "Rerun of",
                    <Link key="r" href={`/console/lab/runs/${run.rerun_of}`}>
                      {shortId(run.rerun_of)}
                    </Link>,
                  ],
                ] as const)
              : []),
            ...(run.error_code
              ? ([["Error", <Mono key="e">{run.error_code}</Mono>]] as const)
              : []),
          ]}
        />
        {inProgress(run.status) ? (
          <LiveRefresh
            intervalSeconds={3}
            readAt={formatTimestamp(now.toISOString())}
          />
        ) : null}
        {canRerun && !inProgress(run.status) ? (
          <ActionForm
            action={rerunBenchmark.bind(null, run.id)}
            className="form form-inline"
          >
            {run.kind === "live" ? (
              <label className="check">
                <input type="checkbox" name="confirm_billable" />I understand
                this calls models again and may be billed
              </label>
            ) : null}
            <div className="btn-row">
              <SubmitButton variant="secondary" pendingLabel="Queueing…">
                Rerun with the same inputs
              </SubmitButton>
            </div>
          </ActionForm>
        ) : null}
      </Panel>

      {run.status === "failed" ? (
        <Notice tone="bad" title="The run failed">
          <Mono>{run.error_code ?? "UNKNOWN"}</Mono>. Rows it finished before
          stopping are kept below.
        </Notice>
      ) : null}

      {report ? (
        <>
          <LabComparison report={report} />
          <Charts report={report} />
          <Panel
            title="Caveats"
            description="Read these before quoting a number."
          >
            <ul>
              {report.caveats.map((note) => (
                <li key={note}>{note}</li>
              ))}
            </ul>
          </Panel>
        </>
      ) : run.status === "succeeded" ? (
        <Notice tone="warn">
          This report is in a shape this console does not show; the exports hold
          all of it.
        </Notice>
      ) : (
        <EmptyState title="No data yet">
          {inProgress(run.status)
            ? "The Lab worker has not finished this run. This page refreshes until it has."
            : "The run produced no report."}
        </EmptyState>
      )}

      <Inputs run={run} report={report} />
      {run.status === "succeeded" || run.status === "failed" ? (
        <Suspense fallback={<TableSkeleton rows={5} />}>
          <Results run={run} canTrace={context.can(PERMISSIONS.tracesRead)} />
        </Suspense>
      ) : null}
    </>
  );
}

export default function RunPage({
  params,
}: PageProps<"/console/lab/runs/[id]">) {
  return (
    <>
      <PageHeader
        title="Lab run"
        description={
          <>
            A benchmark&apos;s report. <Link href="/console/lab">All runs</Link>
          </>
        }
      />
      <Suspense fallback={<TableSkeleton rows={8} />}>
        <Run params={params} />
      </Suspense>
    </>
  );
}
