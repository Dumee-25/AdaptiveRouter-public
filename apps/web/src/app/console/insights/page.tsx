import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { LiveRefresh } from "@/components/client/live-refresh";
import {
  Alerts,
  Provenance,
  SpendTiles,
  WindowFilters,
  WindowNote,
  windowChoice,
} from "@/components/insights";
import {
  LatencyChart,
  StatTile,
  Tiles,
  VolumeChart,
} from "@/components/insights-charts";
import {
  Badge,
  Denied,
  EmptyState,
  Mono,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { LatencyReport, OverviewOut } from "@/lib/control-api.types";
import { attempt, call, currentTime, requireConsoleContext } from "@/lib/dal";
import { formatDuration, formatTimestamp } from "@/lib/format";
import {
  bucketLabel,
  formatCount,
  formatPercent,
  outcomesOf,
  requestStatus,
  skipReason,
} from "@/lib/insights";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Traffic and latency" };

async function Traffic({
  searchParams,
}: {
  searchParams: PageProps<"/console/insights">["searchParams"];
}) {
  const query = await searchParams;
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.insightsRead)) {
    return <Denied what="see Insights" />;
  }
  const now = await currentTime();
  const choice = windowChoice(query, context, now);
  const base = `/api/v1/organizations/${context.membership.organization_id}/insights`;
  const scope = {
    since: choice.since,
    project_id: choice.project === "" ? undefined : choice.project,
  };
  const [overview, latency] = await Promise.all([
    attempt(() =>
      call<OverviewOut>(context.session, `${base}/overview`, { query: scope }),
    ),
    attempt(() =>
      call<LatencyReport>(context.session, `${base}/latency`, { query: scope }),
    ),
  ]);
  if (!overview.ok) return <Problem error={overview.error} />;
  if (!latency.ok) return <Problem error={latency.error} />;
  const o = overview.value;
  const l = latency.value;
  const traces = context.can(PERMISSIONS.tracesRead);

  return (
    <>
      <WindowFilters choice={choice} context={context} />
      <LiveRefresh
        intervalSeconds={15}
        readAt={formatTimestamp(o.generated_at)}
      />
      <WindowNote window={o.window} />

      <Alerts alerts={o.alerts} />

      {o.requests.total === 0 ? (
        <EmptyState title="No data: no requests in this window">
          Requests appear here once an application calls the gateway with one of
          this organization&apos;s keys. Requests refused before routing (an
          invalid key, a malformed body, a key rate limit) are not recorded.
        </EmptyState>
      ) : (
        <>
          <Tiles>
            <StatTile
              label="Requests"
              value={formatCount(o.requests.total)}
              note={`${formatCount(o.requests.streamed)} streamed`}
            />
            <StatTile
              label="Success rate"
              value={formatPercent(o.requests.success_rate_percent)}
              note={`${formatCount(o.requests.by_status.succeeded ?? 0)} succeeded of those that finished`}
            />
            <StatTile
              label="Duration p95"
              value={formatDuration(o.latency.request_duration.p95_ms)}
              note={`p50 ${formatDuration(o.latency.request_duration.p50_ms)} · measured over ${formatCount(o.latency.request_duration.samples)} succeeded requests`}
            />
            <StatTile
              label="First byte p95"
              value={formatDuration(o.latency.upstream_first_byte.p95_ms)}
              note={`p50 ${formatDuration(o.latency.upstream_first_byte.p50_ms)} · ${formatCount(o.latency.upstream_first_byte.samples)} upstream calls`}
            />
            <StatTile
              label="Fell back"
              value={formatCount(o.attempts.requests_with_fallback)}
              note={`${formatCount(o.attempts.fallbacks)} fallback and ${formatCount(o.attempts.retries)} retry calls; ${formatCount(o.attempts.skipped)} targets skipped`}
            />
            {o.spend && o.tokens ? (
              <SpendTiles spend={o.spend} tokens={o.tokens} />
            ) : null}
          </Tiles>
          <Provenance>
            Counts and durations are measured by the gateway and read from its
            records. Percentiles are exact (nearest rank) over every request,
            not sampled.
            {o.decisions.missing > 0
              ? ` ${formatCount(o.decisions.missing)} of ${formatCount(o.decisions.requests)} requests have no recorded routing decision (decisions are dropped under load, never requests).`
              : ""}
          </Provenance>
        </>
      )}

      <Panel
        title="Requests over time"
        description={`${l.bucket === "hour" ? "Hourly" : "Daily"} buckets, UTC. Every bucket of the window is shown, empty ones included.`}
      >
        <VolumeChart
          series={l.series}
          bucket={l.bucket}
          title="Requests over time"
        />
        <LatencyChart
          series={l.series}
          bucket={l.bucket}
          title="Duration of succeeded requests over time"
        />
        <details className="table-toggle">
          <summary>Show as a table</summary>
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">
                Requests and latency per bucket
              </caption>
              <thead>
                <tr>
                  <th scope="col">Bucket (UTC)</th>
                  <th scope="col" className="num">
                    Requests
                  </th>
                  <th scope="col" className="num">
                    ✓ Succeeded
                  </th>
                  <th scope="col" className="num">
                    × Did not succeed
                  </th>
                  <th scope="col" className="num">
                    Fell back
                  </th>
                  <th scope="col" className="num">
                    p50
                  </th>
                  <th scope="col" className="num">
                    p95
                  </th>
                </tr>
              </thead>
              <tbody>
                {l.series.map((point) => {
                  const outcomes = outcomesOf(point.by_status);
                  return (
                    <tr key={point.bucket_start}>
                      <th scope="row">
                        {formatTimestamp(point.bucket_start).replace(
                          " UTC",
                          "",
                        )}
                        <span className="row-sub">
                          {bucketLabel(point.bucket_start, l.bucket)}
                        </span>
                      </th>
                      <td className="num">{point.requests}</td>
                      <td className="num">{outcomes.succeeded}</td>
                      <td className="num">{outcomes.notSucceeded}</td>
                      <td className="num">{point.with_fallback}</td>
                      <td className="num">
                        {formatDuration(point.request_duration.p50_ms)}
                      </td>
                      <td className="num">
                        {formatDuration(point.request_duration.p95_ms)}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </details>
      </Panel>

      <Panel
        title="Deployments"
        description="Every attempt in the window, by the alias and deployment it targeted. Skipped targets were passed over without a call."
      >
        {l.deployments.length === 0 ? (
          <EmptyState title="No data: no attempts in this window" />
        ) : (
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">Reliability per deployment</caption>
              <thead>
                <tr>
                  <th scope="col">Alias</th>
                  <th scope="col" className="num">
                    Calls
                  </th>
                  <th scope="col" className="num">
                    ✓ Succeeded
                  </th>
                  <th scope="col">Did not succeed</th>
                  <th scope="col">Skipped</th>
                  <th scope="col" className="num">
                    First byte p50 / p95
                  </th>
                  <th scope="col" className="num">
                    Duration p95
                  </th>
                </tr>
              </thead>
              <tbody>
                {l.deployments.map((row) => (
                  <tr
                    key={`${row.alias}-${row.deployment?.id ?? "none"}-${row.provider}`}
                  >
                    <th scope="row">
                      <Mono>{row.alias}</Mono>
                      <span className="row-sub">
                        {row.provider}
                        {row.deployment
                          ? ` · ${row.deployment.name ?? "deleted deployment"}${row.deployment.model_id ? ` (${row.deployment.model_id})` : ""}`
                          : ""}
                      </span>
                    </th>
                    <td className="num">{formatCount(row.sent)}</td>
                    <td className="num">
                      {formatCount(row.succeeded)}
                      <span className="row-sub">
                        {formatPercent(row.success_rate_percent)}
                      </span>
                    </td>
                    <td>
                      {[
                        ...row.errors.map((e) => `${e.code} ×${e.count}`),
                        row.interrupted
                          ? `interrupted ×${row.interrupted}`
                          : "",
                        row.cancelled ? `cancelled ×${row.cancelled}` : "",
                      ]
                        .filter(Boolean)
                        .join(", ") || "none"}
                    </td>
                    <td>
                      {row.skips.length === 0
                        ? "none"
                        : row.skips
                            .map((s) => `${skipReason(s.code)} ×${s.count}`)
                            .join(", ")}
                    </td>
                    <td className="num">
                      {formatDuration(row.first_byte.p50_ms)} /{" "}
                      {formatDuration(row.first_byte.p95_ms)}
                    </td>
                    <td className="num">
                      {formatDuration(row.duration.p95_ms)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      <Panel
        title="Requests that did not succeed"
        description="By final status and the error code the client received."
      >
        {l.request_outcomes.length === 0 ? (
          <EmptyState title="None in this window" />
        ) : (
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">
                Requests that did not succeed
              </caption>
              <thead>
                <tr>
                  <th scope="col">Status</th>
                  <th scope="col">Error code</th>
                  <th scope="col" className="num">
                    Requests
                  </th>
                </tr>
              </thead>
              <tbody>
                {l.request_outcomes.map((row) => (
                  <tr key={`${row.status}-${row.error_code ?? ""}`}>
                    <td>
                      <Badge presentation={requestStatus(row.status)} />
                    </td>
                    <td>
                      {row.error_code ? (
                        <Mono>{row.error_code}</Mono>
                      ) : (
                        "none recorded"
                      )}
                      {traces ? (
                        <span className="row-sub">
                          <Link
                            href={`/console/insights/requests?${new URLSearchParams(
                              {
                                range: choice.range.id,
                                status: row.status,
                                ...(row.error_code
                                  ? { error: row.error_code }
                                  : {}),
                                ...(choice.project
                                  ? { project: choice.project }
                                  : {}),
                              },
                            ).toString()}`}
                          >
                            Open these requests
                          </Link>
                        </span>
                      ) : null}
                    </td>
                    <td className="num">{formatCount(row.count)}</td>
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

export default function InsightsPage({
  searchParams,
}: PageProps<"/console/insights">) {
  return (
    <>
      <PageHeader
        title="Traffic and latency"
        description="What the gateway served, how fast, and what failed over, read from its request records."
      />
      <Suspense fallback={<TableSkeleton rows={8} />}>
        <Traffic searchParams={searchParams} />
      </Suspense>
    </>
  );
}
