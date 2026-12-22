import type { Metadata } from "next";
import { Suspense } from "react";

import { Provenance, WindowNote } from "@/components/insights";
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
import {
  consistency,
  durationInterval,
  rate,
  rateInterval,
  signedDuration,
} from "@/lib/adaptive";
import type { CalibrationReport } from "@/lib/control-api.types";
import { attempt, call, currentTime, requireProjectContext } from "@/lib/dal";
import { formatDuration, formatUsd } from "@/lib/format";
import { formatCount, RANGES, rangeOf, sinceFor } from "@/lib/insights";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Calibration" };

async function Calibration({
  searchParams,
}: {
  searchParams: PageProps<"/console/insights/calibration">["searchParams"];
}) {
  const query = await searchParams;
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.insightsRead))
    return <Denied what="see Insights" />;
  const now = await currentTime();
  const range = rangeOf(query.range, "7d");
  const result = await attempt(() =>
    call<CalibrationReport>(
      context.session,
      `/api/v1/projects/${context.project.id}/insights/calibration`,
      { query: { since: sinceFor(range, now) } },
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const report = result.value;
  const spend = context.can(PERMISSIONS.spendRead);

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
      <WindowNote window={report.window} />
      {report.deployments.length === 0 ? (
        <EmptyState title="No data: no routed request finished in this window">
          Every routed request is compared with what the router predicted for
          the deployment it chose.
        </EmptyState>
      ) : (
        <Panel
          title={`Project ${report.project.name ?? context.project.name}`}
          description={`${formatCount(report.requests)} requests${report.truncated ? `, the newest ${formatCount(report.sample_limit)}` : ""}. “Off” means the prediction does not fit the 95% interval of what was measured: correct the deployment's declared values.`}
        >
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">
                Predicted and measured, per deployment
              </caption>
              <thead>
                <tr>
                  <th scope="col">Deployment chosen</th>
                  <th scope="col">Reliability</th>
                  <th scope="col">Latency</th>
                  {spend ? <th scope="col">Cost</th> : null}
                </tr>
              </thead>
              <tbody>
                {report.deployments.map((entry) => (
                  <tr key={`${entry.alias}-${entry.deployment?.id ?? ""}`}>
                    <th scope="row">
                      <Mono>{entry.alias}</Mono>
                      <span className="row-sub">
                        {formatCount(entry.requests)} requests
                      </span>
                    </th>
                    <td>
                      <Badge
                        presentation={consistency(entry.reliability.consistent)}
                      />
                      <span className="row-sub">
                        predicted {rate(entry.reliability.predicted)}, measured{" "}
                        {rate(entry.reliability.observed)} (
                        {formatCount(entry.reliability.succeeded)} of{" "}
                        {formatCount(entry.reliability.samples)})
                      </span>
                      <span className="row-sub">
                        {rateInterval(entry.reliability.interval)}
                      </span>
                    </td>
                    <td>
                      <Badge
                        presentation={consistency(entry.latency.consistent)}
                      />
                      <span className="row-sub">
                        median{" "}
                        {formatDuration(entry.latency.observed_median_ms)}{" "}
                        measured,{" "}
                        {formatDuration(entry.latency.predicted_median_ms)}{" "}
                        predicted ({formatCount(entry.latency.pairs)} calls)
                      </span>
                      <span className="row-sub">
                        {signedDuration(entry.latency.median_difference_ms)};{" "}
                        {durationInterval(
                          entry.latency.median_difference_interval,
                        )}
                      </span>
                    </td>
                    {spend ? (
                      <td>
                        {entry.cost?.ratio
                          ? `${entry.cost.ratio} × the estimate`
                          : "no data"}
                        {entry.cost && entry.cost.pairs > 0 ? (
                          <span className="row-sub">
                            {formatUsd(entry.cost.calculated_usd)} calculated,{" "}
                            {formatUsd(entry.cost.estimated_usd)} estimated (
                            {formatCount(entry.cost.pairs)} calls)
                          </span>
                        ) : null}
                      </td>
                    ) : null}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Provenance>
            <span aria-hidden="true">● </span>Measured.{" "}
            {report.caveats.join(" ")}
          </Provenance>
        </Panel>
      )}
    </>
  );
}

export default function CalibrationPage({
  searchParams,
}: PageProps<"/console/insights/calibration">) {
  return (
    <>
      <PageHeader
        title="Calibration"
        description="What the router predicted for the deployment it chose, against what that call then did."
      />
      <Suspense fallback={<TableSkeleton rows={6} />}>
        <Calibration searchParams={searchParams} />
      </Suspense>
    </>
  );
}
