import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { LiveRefresh } from "@/components/client/live-refresh";
import {
  Provenance,
  SpendTiles,
  WindowFilters,
  WindowNote,
  windowChoice,
} from "@/components/insights";
import { SpendBars, StatTile, Tiles } from "@/components/insights-charts";
import {
  Denied,
  EmptyState,
  Field,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { UsageReport } from "@/lib/control-api.types";
import { attempt, call, currentTime, requireConsoleContext } from "@/lib/dal";
import { formatTimestamp, formatUsd } from "@/lib/format";
import {
  formatCount,
  formatTokens,
  offsetOf,
  oneOf,
  withParams,
} from "@/lib/insights";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Usage and cost" };

const PAGE_SIZE = 50;
const CHART_ROWS = 12;

const GROUPINGS = [
  ["project", "Project"],
  ["model", "Deployment (model)"],
  ["provider", "Provider"],
  ["task_class", "Task class"],
  ["key", "API key"],
  ["day", "Day (UTC)"],
] as const;
type Grouping = (typeof GROUPINGS)[number][0];

async function Usage({
  searchParams,
}: {
  searchParams: PageProps<"/console/insights/usage">["searchParams"];
}) {
  const query = await searchParams;
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.spendRead)) {
    return <Denied what="see spend" />;
  }
  const keys = context.can(PERMISSIONS.keysRead);
  const offered = GROUPINGS.filter(([id]) => id !== "key" || keys);
  const groupBy = oneOf<Grouping>(
    query.group_by,
    offered.map(([id]) => id),
    "project",
  );
  const offset = offsetOf(query.offset);
  const now = await currentTime();
  const choice = windowChoice(query, context, now);
  const params = { ...choice.params, group_by: groupBy };

  const result = await attempt(() =>
    call<UsageReport>(
      context.session,
      `/api/v1/organizations/${context.membership.organization_id}/insights/usage`,
      {
        query: {
          since: choice.since,
          project_id: choice.project === "" ? undefined : choice.project,
          group_by: groupBy,
          limit: PAGE_SIZE,
          offset,
        },
      },
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const report = result.value;
  const { totals } = report;
  const label = offered.find(([id]) => id === groupBy)?.[1] ?? groupBy;

  return (
    <>
      <WindowFilters choice={choice} context={context}>
        <Field label="Group by" htmlFor="group_by">
          <select id="group_by" name="group_by" defaultValue={groupBy}>
            {offered.map(([id, text]) => (
              <option key={id} value={id}>
                {text}
              </option>
            ))}
          </select>
        </Field>
      </WindowFilters>
      <LiveRefresh
        intervalSeconds={30}
        readAt={formatTimestamp(now.toISOString())}
      />
      <WindowNote window={report.window} />

      {totals.requests === 0 ? (
        <EmptyState title="No data: no requests in this window">
          Spend is recorded per upstream call as the gateway settles it. Nothing
          was called in this window.
        </EmptyState>
      ) : (
        <>
          <Tiles>
            <SpendTiles spend={totals.spend} tokens={totals.tokens} />
            <StatTile
              label="Requests"
              value={formatCount(totals.requests)}
              note={`${formatCount(totals.attempts)} upstream calls`}
            />
            {totals.unpriced_attempts > 0 ? (
              <StatTile
                label="Calls without a price"
                value={formatCount(totals.unpriced_attempts)}
                note="Usage was recorded but the deployment had no rate card, so no cost was calculated."
              />
            ) : null}
          </Tiles>
          <Provenance>
            Cost is the sum of each call&apos;s cost record: reported usage
            priced with the deployment&apos;s rate card, or, where the provider
            reported no usage, the upper bound the gateway charged (marked ≤ and
            uncertain). A request that fell back is counted under each
            deployment it called.
          </Provenance>
        </>
      )}

      <Panel title={`By ${label.toLowerCase()}`}>
        {report.data.length === 0 ? (
          <EmptyState title="No data for this grouping" />
        ) : (
          <>
            <SpendBars
              rows={report.data.slice(0, CHART_ROWS).map((group) => ({
                key: group.key,
                label: group.label,
                detail: group.detail,
                calculated: group.spend.calculated_usd,
                upperBound: group.spend.upper_bound_usd,
                total: group.spend.total_usd,
              }))}
            />
            {report.data.length > CHART_ROWS ? (
              <p className="muted">
                The chart shows the first {CHART_ROWS}; the table lists every
                group.
              </p>
            ) : null}
            <div className="table-wrap">
              <table className="data">
                <caption className="sr-only">
                  Spend and tokens by {label.toLowerCase()}
                </caption>
                <thead>
                  <tr>
                    <th scope="col">{label}</th>
                    <th scope="col" className="num">
                      Requests
                    </th>
                    <th scope="col" className="num">
                      Calls
                    </th>
                    <th scope="col" className="num">
                      Calculated
                    </th>
                    <th scope="col" className="num">
                      ≤ Upper bound
                    </th>
                    <th scope="col" className="num">
                      Total
                    </th>
                    <th scope="col">Tokens in / out</th>
                  </tr>
                </thead>
                <tbody>
                  {report.data.map((group) => (
                    <tr key={group.key}>
                      <th scope="row">
                        {group.label}
                        {group.detail ? (
                          <span className="row-sub">{group.detail}</span>
                        ) : null}
                      </th>
                      <td className="num">{formatCount(group.requests)}</td>
                      <td className="num">
                        {formatCount(group.attempts)}
                        {group.unpriced_attempts > 0 ? (
                          <span className="row-sub">
                            {group.unpriced_attempts} without a price
                          </span>
                        ) : null}
                      </td>
                      <td className="num">
                        {formatUsd(group.spend.calculated_usd)}
                      </td>
                      <td className="num">
                        {group.spend.attempts_uncertain > 0
                          ? `≤ ${formatUsd(group.spend.upper_bound_usd)}`
                          : formatUsd(group.spend.upper_bound_usd)}
                      </td>
                      <td className="num">
                        {group.spend.attempts_uncertain > 0 ? "≤ " : ""}
                        {formatUsd(group.spend.total_usd)}
                      </td>
                      <td>
                        {formatTokens(
                          group.tokens.input_reported,
                          group.tokens.input_upper_bound,
                        )}
                        <span className="row-sub">
                          {formatTokens(
                            group.tokens.output_reported,
                            group.tokens.output_upper_bound,
                          )}
                        </span>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <nav aria-label="Pages" className="pager">
              {offset > 0 ? (
                <Link
                  className="btn btn-quiet"
                  href={withParams("/console/insights/usage", params, {
                    offset: String(Math.max(0, offset - PAGE_SIZE)),
                  })}
                >
                  ← Previous
                </Link>
              ) : (
                <span />
              )}
              {offset + PAGE_SIZE < report.total ? (
                <Link
                  className="btn btn-quiet"
                  href={withParams("/console/insights/usage", params, {
                    offset: String(offset + PAGE_SIZE),
                  })}
                >
                  Next →
                </Link>
              ) : null}
            </nav>
          </>
        )}
      </Panel>
    </>
  );
}

export default function UsagePage({
  searchParams,
}: PageProps<"/console/insights/usage">) {
  return (
    <>
      <PageHeader
        title="Usage and cost"
        description="What upstream calls cost and how many tokens they used, from the gateway's cost and usage records."
      />
      <Suspense fallback={<TableSkeleton rows={8} />}>
        <Usage searchParams={searchParams} />
      </Suspense>
    </>
  );
}
