/**
 * Pieces the Insights pages share: the window and project filter, alerts, the
 * spend summary and the provenance notes. Server components.
 */
import Link from "next/link";
import type { ReactNode } from "react";

import { StatTile } from "@/components/insights-charts";
import { Badge, Field } from "@/components/ui";
import type {
  InsightsAlert,
  InsightsWindow,
  SpendTotals,
  TokenTotals,
} from "@/lib/control-api.types";
import type { ConsoleContext } from "@/lib/dal";
import { formatTimestamp, formatUsd, plural } from "@/lib/format";
import {
  alertSeverity,
  formatCount,
  formatTokens,
  projectOf,
  RANGES,
  rangeOf,
  sinceFor,
  type Range,
} from "@/lib/insights";

type SearchParams = Record<string, string | string[] | undefined>;

export interface WindowChoice {
  range: Range;
  /** "" for the whole organization. */
  project: string;
  since: string;
  /** The page's own parameters, for links that keep them. */
  params: Record<string, string>;
}

export function windowChoice(
  query: SearchParams,
  context: ConsoleContext,
  now: Date,
): WindowChoice {
  const range = rangeOf(query.range);
  const project = projectOf(query.project, context.projects);
  return {
    range,
    project,
    since: sinceFor(range, now),
    params: { range: range.id, project },
  };
}

/** One row of filters above everything they scope. A plain GET form: no script needed. */
export function WindowFilters({
  choice,
  context,
  children,
}: {
  choice: WindowChoice;
  context: ConsoleContext;
  children?: ReactNode;
}) {
  return (
    <form method="get" className="form form-inline insights-filters">
      <Field label="Window" htmlFor="range">
        <select id="range" name="range" defaultValue={choice.range.id}>
          {RANGES.map((range) => (
            <option key={range.id} value={range.id}>
              {range.label}
            </option>
          ))}
        </select>
      </Field>
      <Field label="Project" htmlFor="project">
        <select id="project" name="project" defaultValue={choice.project}>
          <option value="">All projects</option>
          {context.projects.map((p) => (
            <option key={p.id} value={p.id}>
              {p.name}
            </option>
          ))}
        </select>
      </Field>
      {children}
      <div className="btn-row">
        <button type="submit" className="btn btn-secondary">
          Apply
        </button>
      </div>
    </form>
  );
}

export function WindowNote({ window }: { window: InsightsWindow }) {
  const basis = {
    request_started_at:
      "Requests are placed by when they started; their attempts, usage and cost count with them.",
    shadow_decision_created_at:
      "Shadow decisions are placed by when they were recorded.",
    live_shadow_created_at: "Live shadow calls are placed by when they ended.",
  }[window.basis];
  return (
    <p className="muted window-note">
      {formatTimestamp(window.since)} to {formatTimestamp(window.until)}.{" "}
      {basis}
    </p>
  );
}

export function Alerts({
  alerts,
  empty,
}: {
  alerts: readonly InsightsAlert[];
  empty?: ReactNode;
}) {
  if (alerts.length === 0) return empty ? <>{empty}</> : null;
  return (
    <ul className="alerts">
      {alerts.map((alert, index) => (
        <li key={`${alert.code}-${alert.project?.id ?? ""}-${index}`}>
          <Badge presentation={alertSeverity(alert.severity)} />
          <div>
            <p className="alert-message">
              {alert.message}
              {alert.count !== null && alert.count !== undefined
                ? ` (${formatCount(alert.count)})`
                : ""}
            </p>
            <p className="row-sub">
              <code className="mono">{alert.code}</code>
              {alert.project
                ? ` · ${alert.project.name ?? "deleted project"}`
                : ""}
            </p>
          </div>
        </li>
      ))}
    </ul>
  );
}

/** Spend as tiles, the upper-bound part labelled uncertain wherever it is not zero. */
export function SpendTiles({
  spend,
  tokens,
}: {
  spend: SpendTotals;
  tokens: TokenTotals;
}) {
  const uncertain = spend.attempts_uncertain > 0;
  const atMost = (upperBound: number) => (upperBound > 0 ? "≤ " : "");
  return (
    <>
      <StatTile
        label="Spend"
        value={`${uncertain ? "≤ " : ""}${formatUsd(spend.total_usd)}`}
        note={
          uncertain
            ? `${formatUsd(spend.calculated_usd)} calculated + ${formatUsd(spend.upper_bound_usd)} upper bound (uncertain, ${plural(spend.attempts_uncertain, "call")})`
            : `Calculated from reported usage (${plural(spend.attempts_costed, "call")})`
        }
      />
      <StatTile
        label="Tokens in"
        value={`${atMost(tokens.input_upper_bound)}${formatCount(tokens.input_reported + tokens.input_upper_bound)}`}
        note={formatTokens(tokens.input_reported, tokens.input_upper_bound)}
      />
      <StatTile
        label="Tokens out"
        value={`${atMost(tokens.output_upper_bound)}${formatCount(tokens.output_reported + tokens.output_upper_bound)}`}
        note={formatTokens(tokens.output_reported, tokens.output_upper_bound)}
      />
    </>
  );
}

/** Where the numbers on a page come from, in one line. */
export function Provenance({ children }: { children: ReactNode }) {
  return <p className="provenance">{children}</p>;
}

export function TraceLink({ requestId }: { requestId: string }) {
  return (
    <Link href={`/console/insights/requests/${requestId}`}>
      <code className="mono">{requestId.slice(0, 16)}…</code>
    </Link>
  );
}
