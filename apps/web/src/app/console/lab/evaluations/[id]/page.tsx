import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Suspense } from "react";

import {
  purgeEvaluationItems,
  startEvaluationRun,
  versionEvaluationSet,
} from "@/app/console/actions/lab";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { ConfirmAction } from "@/components/client/confirm-action";
import { LiveRefresh } from "@/components/client/live-refresh";
import { MetricBars, RunStatusBadge } from "@/components/lab";
import {
  Denied,
  EmptyState,
  Facts,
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
  EvaluationRunList,
  EvaluationSetDetail,
} from "@/lib/control-api.types";
import { attempt, call, currentTime, requireConsoleContext } from "@/lib/dal";
import { formatTimestamp, formatUsd, shortId } from "@/lib/format";
import { inProgress, ratePercent } from "@/lib/lab";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Evaluation set" };

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

interface SummaryEntry {
  alias?: string;
  deployment_name?: string | null;
  sample_count?: number;
  passed_count?: number;
  failed_count?: number;
  error_count?: number;
  pass_rate?: string | null;
  passed?: boolean | null;
  recorded?: boolean;
  stopped?: string | null;
}

function verdict(passed: boolean | null | undefined): string {
  if (passed === true) return "✓ meets the bar";
  if (passed === false) return "× below the bar";
  return "– no bar";
}

async function EvaluationSet({
  params,
}: {
  params: PageProps<"/console/lab/evaluations/[id]">["params"];
}) {
  const { id } = await params;
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.labRead)) return <Denied what="see Lab" />;
  if (!UUID.test(id)) notFound();
  const now = await currentTime();
  const [detail, runs] = await Promise.all([
    attempt(() =>
      call<EvaluationSetDetail>(
        context.session,
        `/api/v1/evaluation-sets/${id}`,
      ),
    ),
    attempt(() =>
      call<EvaluationRunList>(
        context.session,
        `/api/v1/evaluation-sets/${id}/runs`,
        { query: { limit: 20 } },
      ),
    ),
  ]);
  if (!detail.ok) {
    if (detail.error.status === 404) notFound();
    return <Problem error={detail.error} />;
  }
  if (!runs.ok) return <Problem error={runs.error} />;
  const set = detail.value;
  const canManage = context.can(PERMISSIONS.evaluationsManage);
  const aliases =
    canManage && set.items_available
      ? await attempt(() =>
          call<AliasList>(
            context.session,
            `/api/v1/projects/${set.project_id}/aliases`,
          ),
        )
      : null;
  const busy = runs.value.data.some((run) => inProgress(run.status));
  const current = set.results.filter(
    (result) => result.evaluation_set_version === set.version,
  );

  return (
    <>
      <Panel
        title={set.name}
        description={`Task class ${set.task_class}. Items are sealed: no page or API returns them.`}
      >
        <Facts
          items={[
            ["Version", String(set.version)],
            ["Items", String(set.item_count)],
            ["Scoring", <Mono key="m">{set.scoring_method}</Mono>],
            [
              "Pass bar",
              set.pass_bar === null
                ? "none"
                : `${set.pass_bar}, at least ${set.min_samples ?? 1} samples`,
            ],
            ["Maximum answer tokens", String(set.max_output_tokens)],
            [
              "Origin",
              set.synthetic ? <Tag key="s">synthetic</Tag> : "real examples",
            ],
            [
              "Content digest",
              set.content_digest ? <Mono>{set.content_digest}</Mono> : "—",
            ],
            [
              "Items held",
              set.items_available
                ? "✓ yes, sealed to the Lab worker's key"
                : set.items_purged_at
                  ? `× deleted ${formatTimestamp(set.items_purged_at)}`
                  : "– not managed by Lab",
            ],
          ]}
        />
      </Panel>

      <Panel
        title="Quality results"
        description="What quality gates read, per deployment and capability version. Results for earlier versions of the set no longer count."
      >
        {current.length === 0 ? (
          <EmptyState title={`No data: no results for version ${set.version}`}>
            A quality gate that requires this set admits no deployment until a
            run records one (or warns, if the policy says so).
          </EmptyState>
        ) : (
          <>
            <MetricBars
              caption={`Pass rate by deployment, version ${set.version} (live measured)`}
              max={1}
              bars={current.map((result) => ({
                key: `${result.deployment_id}-${result.capability_version}`,
                label: result.deployment_name ?? shortId(result.deployment_id),
                detail: verdict(result.passed),
                value: Number(result.pass_rate),
                text: `${ratePercent(result.pass_rate)} of ${result.sample_count}`,
              }))}
            />
            <div className="table-wrap">
              <table className="data">
                <caption>The same results as a table</caption>
                <thead>
                  <tr>
                    <th scope="col">Deployment</th>
                    <th scope="col" className="num">
                      Samples
                    </th>
                    <th scope="col" className="num">
                      Pass rate
                    </th>
                    <th scope="col">Against the bar</th>
                    <th scope="col" className="num">
                      Errors
                    </th>
                    <th scope="col">Source</th>
                    <th scope="col">Evaluated</th>
                  </tr>
                </thead>
                <tbody>
                  {current.map((result) => (
                    <tr
                      key={`${result.deployment_id}-${result.capability_version}`}
                    >
                      <th scope="row">
                        {result.deployment_name ??
                          shortId(result.deployment_id)}
                        <span className="row-sub">
                          capability v{result.capability_version}
                        </span>
                      </th>
                      <td className="num">{result.sample_count}</td>
                      <td className="num">{ratePercent(result.pass_rate)}</td>
                      <td>{verdict(result.passed)}</td>
                      <td className="num">{result.error_count ?? "—"}</td>
                      <td>
                        {result.source === "lab"
                          ? "Lab run (live measured)"
                          : `${result.source} (synthetic seed data)`}
                      </td>
                      <td>{formatTimestamp(result.evaluated_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        )}
      </Panel>

      <Panel title="Runs">
        {busy ? (
          <LiveRefresh
            intervalSeconds={3}
            readAt={formatTimestamp(now.toISOString())}
          />
        ) : null}
        {runs.value.data.length === 0 ? (
          <EmptyState title="No data: no runs yet" />
        ) : (
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">Evaluation runs</caption>
              <thead>
                <tr>
                  <th scope="col">Run</th>
                  <th scope="col">Status</th>
                  <th scope="col" className="num">
                    Version
                  </th>
                  <th scope="col">Per deployment (live measured)</th>
                  <th scope="col" className="num">
                    Spent
                  </th>
                </tr>
              </thead>
              <tbody>
                {runs.value.data.map((run) => (
                  <tr key={run.id}>
                    <td>
                      <Mono>{shortId(run.id)}</Mono>
                      <span className="row-sub">
                        {formatTimestamp(run.created_at)}
                      </span>
                    </td>
                    <td>
                      <RunStatusBadge status={run.status} />
                      {run.error_code ? (
                        <span className="row-sub">
                          <Mono>{run.error_code}</Mono>
                        </span>
                      ) : null}
                    </td>
                    <td className="num">{run.set_version}</td>
                    <td>
                      {((run.summary ?? []) as SummaryEntry[]).length === 0
                        ? "—"
                        : ((run.summary ?? []) as SummaryEntry[]).map(
                            (entry) => (
                              <span key={entry.alias ?? ""} className="row-sub">
                                {entry.deployment_name ?? entry.alias}:{" "}
                                {entry.recorded
                                  ? `${ratePercent(entry.pass_rate)} (${entry.passed_count}/${entry.sample_count}), ${verdict(entry.passed)}`
                                  : `not recorded${entry.stopped ? ` (${entry.stopped})` : ""}`}
                              </span>
                            ),
                          )}
                    </td>
                    <td className="num">
                      {run.spent_uncertain ? "≤ " : ""}
                      {formatUsd(run.spent_usd)} of{" "}
                      {formatUsd(run.max_spend_usd)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {canManage && set.items_available ? (
        <Panel
          title="Run the set"
          description="Each item is sent once to each deployment through the gateway (origin “lab”, metered and charged to the project's budgets), scored, and a quality result recorded per deployment. Only deployments on the operator's Lab list and with a price can be chosen."
        >
          {aliases === null || !aliases.ok ? (
            aliases && !aliases.ok ? (
              <Problem error={aliases.error} />
            ) : null
          ) : aliases.value.data.length === 0 ? (
            <EmptyState title="No data: the project has no model aliases" />
          ) : (
            <ActionForm
              action={startEvaluationRun.bind(null, set.id)}
              className="form"
            >
              <fieldset className="field">
                <legend>Deployments</legend>
                <div className="check-list">
                  {aliases.value.data.map((alias) => {
                    const primary = [...alias.deployments].sort(
                      (a, b) => a.priority - b.priority,
                    )[0];
                    if (!primary) return null;
                    return (
                      <label key={alias.alias} className="check">
                        <input
                          type="checkbox"
                          name="deployment_id"
                          value={primary.deployment_id}
                        />
                        {primary.deployment_name}{" "}
                        <span className="muted">(alias {alias.alias})</span>
                      </label>
                    );
                  })}
                </div>
              </fieldset>
              <Field
                label="Spending limit (US$)"
                htmlFor="ev-run-limit"
                hint="Must cover the run's estimated upper bound; the worker stops at it."
              >
                <input
                  id="ev-run-limit"
                  name="max_spend_usd"
                  inputMode="decimal"
                  required
                  autoComplete="off"
                />
              </Field>
              <label className="check">
                <input type="checkbox" name="confirm_billable" />I understand
                this calls models through the gateway and may be billed
              </label>
              <div className="btn-row">
                <SubmitButton pendingLabel="Queueing…">Start run</SubmitButton>
              </div>
            </ActionForm>
          )}
        </Panel>
      ) : null}

      {canManage ? (
        <Panel
          title="Upload a new version"
          description="Replaces the items. Results of earlier versions stop counting for quality gates, so gated policies admit nobody for this task class until a new run records results."
        >
          <ActionForm
            action={versionEvaluationSet.bind(null, set.id)}
            className="form"
          >
            <Field
              label="Instructions (system message)"
              htmlFor="ev-v-instructions"
            >
              <input
                id="ev-v-instructions"
                name="instructions"
                autoComplete="off"
              />
            </Field>
            <Field label="Items, one JSON object per line" htmlFor="ev-v-items">
              <textarea id="ev-v-items" name="items" required rows={8} />
            </Field>
            <div className="btn-row">
              <SubmitButton variant="secondary" pendingLabel="Sealing…">
                Upload version {set.version + 1}
              </SubmitButton>
            </div>
          </ActionForm>
          {set.items_available ? (
            <div className="item-actions">
              <ConfirmAction
                label="Delete the items…"
                confirmLabel="Delete the items"
                prompt={
                  <>
                    Delete the sealed items of <strong>{set.name}</strong>? The
                    recorded results stay. Nothing can be run until a new
                    version is uploaded, and the items cannot be recovered.
                  </>
                }
                action={purgeEvaluationItems.bind(null, set.id)}
              />
            </div>
          ) : null}
        </Panel>
      ) : null}
    </>
  );
}

export default function EvaluationSetPage({
  params,
}: PageProps<"/console/lab/evaluations/[id]">) {
  return (
    <>
      <PageHeader
        title="Evaluation set"
        description={
          <>
            Results, runs and versions.{" "}
            <Link href="/console/lab/evaluations">All sets</Link>
          </>
        }
      />
      <Suspense fallback={<TableSkeleton rows={6} />}>
        <EvaluationSet params={params} />
      </Suspense>
    </>
  );
}
