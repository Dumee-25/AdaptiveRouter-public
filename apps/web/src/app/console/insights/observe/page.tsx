import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { LiveRefresh } from "@/components/client/live-refresh";
import { Provenance, WindowNote } from "@/components/insights";
import { LiveShadowPanel, LiveShadowResults } from "@/components/live-shadow";
import { StatTile, Tiles } from "@/components/insights-charts";
import {
  Badge,
  Denied,
  EmptyState,
  Field,
  Mono,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { ObserveModeReport, PolicyRef } from "@/lib/control-api.types";
import { attempt, call, currentTime, requireProjectContext } from "@/lib/dal";
import { formatDuration, formatTimestamp, formatUsd } from "@/lib/format";
import {
  formatCount,
  formatPercent,
  RANGES,
  rangeOf,
  sinceFor,
} from "@/lib/insights";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Observe mode" };

function policyText(policy: PolicyRef | null | undefined): string {
  if (!policy) return "none";
  return `${policy.name ?? "deleted policy"} v${policy.version ?? "?"}`;
}

async function Observe({
  searchParams,
}: {
  searchParams: PageProps<"/console/insights/observe">["searchParams"];
}) {
  const query = await searchParams;
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.insightsRead))
    return <Denied what="see Insights" />;
  const now = await currentTime();
  const range = rangeOf(query.range, "7d");

  const result = await attempt(() =>
    call<ObserveModeReport>(
      context.session,
      `/api/v1/projects/${context.project.id}/insights/observe-mode`,
      { query: { since: sinceFor(range, now) } },
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const report = result.value;
  const estimates = report.estimates;

  return (
    <>
      <form method="get" className="form form-inline insights-filters">
        <Field label="Window" htmlFor="range">
          <select id="range" name="range" defaultValue={range.id}>
            {RANGES.map((r) => (
              <option key={r.id} value={r.id}>
                {r.label}
              </option>
            ))}
          </select>
        </Field>
        <div className="btn-row">
          <button type="submit" className="btn btn-secondary">
            Apply
          </button>
        </div>
      </form>
      <LiveRefresh
        intervalSeconds={30}
        readAt={formatTimestamp(now.toISOString())}
      />
      <WindowNote window={report.window} />

      <Panel title={`Project ${report.project.name ?? context.project.name}`}>
        <Tiles>
          <StatTile
            label="Default policy"
            value={policyText(report.active_policy)}
            note="Serves requests that name no policy"
          />
          <StatTile
            label="Shadow policy"
            value={policyText(report.shadow_policy)}
            note={
              report.shadow_policy
                ? "Evaluated beside it; its choice is never the answer served"
                : "Not set for this project"
            }
          />
          <StatTile
            label="Shadow decisions"
            value={formatCount(report.shadow_decisions)}
            note="Recorded in this window"
          />
          <StatTile
            label="Same choice"
            value={formatPercent(report.agreement_percent)}
            note={`${formatCount(report.agreed)} of ${formatCount(report.compared)} decisions where both chose`}
          />
        </Tiles>
        {context.can(PERMISSIONS.policiesRead) ? (
          <p className="muted">
            Set or clear the shadow policy on the{" "}
            <Link href="/console/policies">Policies</Link> page.
          </p>
        ) : null}
      </Panel>

      <LiveShadowPanel context={context} />
      <LiveShadowResults context={context} since={sinceFor(range, now)} />

      {report.shadow_decisions === 0 ? (
        <EmptyState title="No data: no shadow decisions in this window">
          {report.shadow_policy
            ? "Shadow decisions are recorded beside each routed request of this project. None were recorded in this window (they are dropped, never the request, when the recorder is busy)."
            : "Choose a shadow policy for this project, and every routed request will also record what it would have chosen."}
        </EmptyState>
      ) : (
        <>
          <Panel
            title="Choices"
            description="For each request, the alias its serving policy chose (the project's default, or the policy the request named) and the alias the shadow policy would have chosen."
          >
            <div className="table-wrap">
              <table className="data">
                <caption className="sr-only">Served and shadow choices</caption>
                <thead>
                  <tr>
                    <th scope="col">Serving policy chose</th>
                    <th scope="col">Shadow policy would choose</th>
                    <th scope="col">Same?</th>
                    <th scope="col" className="num">
                      Requests
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {report.pairs.map((pair) => (
                    <tr
                      key={`${pair.served_alias ?? ""}-${pair.shadow_alias ?? ""}`}
                    >
                      <td>
                        {pair.served_alias ? (
                          <Mono>{pair.served_alias}</Mono>
                        ) : (
                          "nothing eligible"
                        )}
                      </td>
                      <td>
                        {pair.shadow_alias ? (
                          <Mono>{pair.shadow_alias}</Mono>
                        ) : (
                          "nothing eligible"
                        )}
                      </td>
                      <td>
                        <Badge
                          presentation={
                            pair.agrees
                              ? { tone: "ok", symbol: "=", text: "Same" }
                              : {
                                  tone: "neutral",
                                  symbol: "≠",
                                  text: "Different",
                                }
                          }
                        />
                      </td>
                      <td className="num">{formatCount(pair.count)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {report.by_shadow_version.length > 1 ? (
              <p className="muted">
                Recorded under{" "}
                {report.by_shadow_version
                  .map(
                    (v) => `${policyText(v.policy)} (${formatCount(v.count)})`,
                  )
                  .join(", ")}
                .
              </p>
            ) : null}
          </Panel>

          <Panel
            title="Estimated difference"
            description="Router estimates for both routes of the same requests. Not measured savings."
          >
            {estimates ? (
              <>
                <div className="table-wrap">
                  <table className="data">
                    <caption className="sr-only">
                      Estimated cost and latency, served versus shadow
                    </caption>
                    <thead>
                      <tr>
                        <th scope="col">Route</th>
                        <th scope="col" className="num">
                          Estimated cost (sum)
                        </th>
                        <th scope="col" className="num">
                          Predicted latency p50
                        </th>
                        <th scope="col" className="num">
                          Predicted latency p95
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      <tr>
                        <th scope="row">Serving policy&apos;s choice</th>
                        <td className="num">
                          {formatUsd(estimates.served.estimated_cost_usd)}
                        </td>
                        <td className="num">
                          {formatDuration(
                            estimates.served.predicted_latency_p50_ms,
                          )}
                        </td>
                        <td className="num">
                          {formatDuration(
                            estimates.served.predicted_latency_p95_ms,
                          )}
                        </td>
                      </tr>
                      <tr>
                        <th scope="row">Shadow policy&apos;s choice</th>
                        <td className="num">
                          {formatUsd(estimates.shadow.estimated_cost_usd)}
                        </td>
                        <td className="num">
                          {formatDuration(
                            estimates.shadow.predicted_latency_p50_ms,
                          )}
                        </td>
                        <td className="num">
                          {formatDuration(
                            estimates.shadow.predicted_latency_p95_ms,
                          )}
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <p>
                  Estimated difference (shadow minus serving):{" "}
                  <strong>
                    {estimates.cost_difference_usd === null ||
                    estimates.cost_difference_usd === undefined
                      ? "not enough estimates"
                      : `${estimates.cost_difference_usd.startsWith("-") ? "−" : "+"}${formatUsd(estimates.cost_difference_usd.replace(/^-/, ""))}`}
                    {estimates.cost_difference_percent
                      ? ` (${estimates.cost_difference_percent}%)`
                      : ""}
                  </strong>{" "}
                  over {formatCount(estimates.cost_pairs)} requests with a cost
                  estimate on both sides
                  {estimates.sampled
                    ? `, the newest ${formatCount(estimates.sample_limit)}`
                    : ""}
                  .
                </p>
                <Provenance>
                  <span aria-hidden="true">≈ </span>Estimated.{" "}
                  {estimates.methodology}
                </Provenance>
              </>
            ) : (
              <p className="muted">
                Your role does not include spend, so cost estimates are not
                shown.
              </p>
            )}
          </Panel>
        </>
      )}
    </>
  );
}

export default function ObservePage({
  searchParams,
}: PageProps<"/console/insights/observe">) {
  return (
    <>
      <PageHeader
        title="Observe mode"
        description="What this project's shadow policy would have chosen, next to what the active policy served."
      />
      <Suspense fallback={<TableSkeleton rows={6} />}>
        <Observe searchParams={searchParams} />
      </Suspense>
    </>
  );
}
