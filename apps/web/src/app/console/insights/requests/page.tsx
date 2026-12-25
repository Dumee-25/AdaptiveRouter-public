import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { LiveRefresh } from "@/components/client/live-refresh";
import {
  TraceLink,
  WindowFilters,
  WindowNote,
  windowChoice,
} from "@/components/insights";
import {
  Badge,
  Denied,
  EmptyState,
  Field,
  Mono,
  PageHeader,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { RequestList } from "@/lib/control-api.types";
import { attempt, call, currentTime, requireConsoleContext } from "@/lib/dal";
import {
  formatDuration,
  formatRelative,
  formatTimestamp,
  formatUsd,
  plural,
} from "@/lib/format";
import {
  offsetOf,
  oneOf,
  requestIdOf,
  requestStatus,
  tokenOf,
  withParams,
} from "@/lib/insights";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Decision Explorer" };

const PAGE_SIZE = 50;
const STATUSES = [
  "",
  "succeeded",
  "failed",
  "rejected",
  "interrupted",
  "cancelled",
  "in_progress",
] as const;
const SORTS = ["started_at", "duration_ms", "cost_usd"] as const;

async function Requests({
  searchParams,
}: {
  searchParams: PageProps<"/console/insights/requests">["searchParams"];
}) {
  const query = await searchParams;
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.tracesRead)) {
    return <Denied what="see request traces" />;
  }
  const spend = context.can(PERMISSIONS.spendRead);
  const now = await currentTime();
  const choice = windowChoice(query, context, now);
  const filters = {
    status: oneOf(query.status, STATUSES, ""),
    fallback: oneOf(query.fallback, ["", "yes", "no"] as const, ""),
    origin: oneOf(query.origin, ["", "api", "lab", "shadow"] as const, ""),
    alias: tokenOf(query.alias),
    provider: tokenOf(query.provider, 32),
    error: tokenOf(query.error, 40),
    task_class: tokenOf(query.task_class, 32),
    policy: tokenOf(query.policy),
    request_id: requestIdOf(query.request_id),
    sort: oneOf(
      query.sort,
      spend ? SORTS : (["started_at", "duration_ms"] as const),
      "started_at",
    ),
    order: oneOf(query.order, ["desc", "asc"] as const, "desc"),
  };
  const offset = offsetOf(query.offset);
  const params: Record<string, string> = { ...choice.params, ...filters };

  const result = await attempt(() =>
    call<RequestList>(
      context.session,
      `/api/v1/organizations/${context.membership.organization_id}/requests`,
      {
        query: {
          since: choice.since,
          project_id: choice.project || undefined,
          status: filters.status || undefined,
          has_fallback:
            filters.fallback === "" ? undefined : filters.fallback === "yes",
          origin: filters.origin || undefined,
          alias: filters.alias || undefined,
          provider: filters.provider || undefined,
          error: filters.error || undefined,
          task_class: filters.task_class || undefined,
          policy: filters.policy || undefined,
          request_id: filters.request_id || undefined,
          sort: filters.sort,
          order: filters.order,
          limit: PAGE_SIZE,
          offset,
        },
      },
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const list = result.value;
  const filtered = Object.entries(filters).some(
    ([name, value]) => !["sort", "order"].includes(name) && value !== "",
  );

  return (
    <>
      <WindowFilters choice={choice} context={context}>
        <Field label="Status" htmlFor="status">
          <select id="status" name="status" defaultValue={filters.status}>
            {STATUSES.map((status) => (
              <option key={status} value={status}>
                {status === "" ? "Any" : requestStatus(status).text}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Fell back" htmlFor="fallback">
          <select id="fallback" name="fallback" defaultValue={filters.fallback}>
            <option value="">Either</option>
            <option value="yes">Fell back</option>
            <option value="no">Did not fall back</option>
          </select>
        </Field>
        <Field label="Served by alias" htmlFor="alias">
          <input
            id="alias"
            name="alias"
            defaultValue={filters.alias}
            maxLength={63}
          />
        </Field>
        <Field label="Made by" htmlFor="origin">
          <select id="origin" name="origin" defaultValue={filters.origin}>
            <option value="">Anyone</option>
            <option value="api">Applications (API keys)</option>
            <option value="lab">Tenax Lab</option>
            <option value="shadow">Live shadow</option>
          </select>
        </Field>
        <Field label="Provider called" htmlFor="provider">
          <input
            id="provider"
            name="provider"
            defaultValue={filters.provider}
            maxLength={32}
          />
        </Field>
        <Field label="Error or skip code" htmlFor="error">
          <input
            id="error"
            name="error"
            defaultValue={filters.error}
            maxLength={40}
          />
        </Field>
        <Field label="Task class" htmlFor="task_class">
          <input
            id="task_class"
            name="task_class"
            defaultValue={filters.task_class}
            maxLength={32}
          />
        </Field>
        <Field label="Policy" htmlFor="policy">
          <input
            id="policy"
            name="policy"
            defaultValue={filters.policy}
            maxLength={63}
          />
        </Field>
        <Field label="Request id" htmlFor="request_id">
          <input
            id="request_id"
            name="request_id"
            defaultValue={filters.request_id}
            maxLength={36}
            placeholder="req_…"
          />
        </Field>
        <Field label="Sort by" htmlFor="sort">
          <select id="sort" name="sort" defaultValue={filters.sort}>
            <option value="started_at">Start time</option>
            <option value="duration_ms">Duration</option>
            {spend ? <option value="cost_usd">Cost</option> : null}
          </select>
        </Field>
        <Field label="Order" htmlFor="order">
          <select id="order" name="order" defaultValue={filters.order}>
            <option value="desc">Highest / newest first</option>
            <option value="asc">Lowest / oldest first</option>
          </select>
        </Field>
      </WindowFilters>
      <LiveRefresh
        intervalSeconds={15}
        readAt={formatTimestamp(now.toISOString())}
      />
      <WindowNote window={list.window} />

      {list.data.length === 0 ? (
        <EmptyState
          title={
            filtered
              ? "No data: no request matches these filters"
              : "No data: no requests in this window"
          }
        >
          Only governed requests are recorded: one refused before routing (an
          invalid key, a malformed body, a key rate limit) has no trace.
        </EmptyState>
      ) : (
        <>
          <p className="muted">
            {plural(list.total, "request")}. Metadata only: no prompt or
            response is stored.
            {list.keys_visible
              ? ""
              : " Your role does not show which key made a request."}
          </p>
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">Requests</caption>
              <thead>
                <tr>
                  <th scope="col">Request</th>
                  <th scope="col">Status</th>
                  <th scope="col">Served by</th>
                  <th scope="col">Attempts</th>
                  <th scope="col" className="num">
                    Duration
                  </th>
                  {list.spend_visible ? (
                    <th scope="col" className="num">
                      Cost
                    </th>
                  ) : null}
                  <th scope="col">Decision</th>
                </tr>
              </thead>
              <tbody>
                {list.data.map((item) => (
                  <tr key={item.request_id}>
                    <th scope="row">
                      <TraceLink requestId={item.request_id} />
                      <span
                        className="row-sub"
                        title={formatTimestamp(item.started_at)}
                      >
                        {formatRelative(item.started_at, now)} ·{" "}
                        {item.project.name ?? "deleted project"} ·{" "}
                        <Mono>{item.task_class}</Mono>
                        {item.origin === "lab" ? " · made by Tenax Lab" : ""}
                        {item.origin === "shadow" ? " · live shadow call" : ""}
                        {item.canary ? ` · canary: ${item.canary.arm}` : ""}
                        {item.key
                          ? ` · key ${item.key.name ?? item.key.prefix ?? "deleted"}`
                          : ""}
                      </span>
                    </th>
                    <td>
                      <Badge presentation={requestStatus(item.status)} />
                      {item.error_code ? (
                        <span className="row-sub">
                          <Mono>{item.error_code}</Mono>
                        </span>
                      ) : null}
                    </td>
                    <td>
                      {item.served_alias ? (
                        <Mono>{item.served_alias}</Mono>
                      ) : (
                        "—"
                      )}
                      {item.served_provider ? (
                        <span className="row-sub">{item.served_provider}</span>
                      ) : null}
                    </td>
                    <td>
                      {item.attempts_sent} call
                      {item.attempts_sent === 1 ? "" : "s"}
                      <span className="row-sub">
                        {[
                          item.retries ? `${item.retries} retry` : "",
                          item.fallbacks ? `↪ ${item.fallbacks} fallback` : "",
                          item.skipped ? `↷ ${item.skipped} skipped` : "",
                        ]
                          .filter(Boolean)
                          .join(" · ") || "first target"}
                      </span>
                    </td>
                    <td className="num">{formatDuration(item.duration_ms)}</td>
                    {list.spend_visible ? (
                      <td className="num">
                        {item.cost_usd === null || item.cost_usd === undefined
                          ? "—"
                          : `${item.cost_uncertain ? "≤ " : ""}${formatUsd(item.cost_usd)}`}
                        {item.cost_uncertain ? (
                          <span className="row-sub">uncertain</span>
                        ) : null}
                      </td>
                    ) : null}
                    <td>
                      {item.decision_recorded ? (
                        item.policy ? (
                          `${item.policy.name ?? "deleted policy"} v${item.policy.version ?? "?"}`
                        ) : (
                          "recorded"
                        )
                      ) : (
                        <span className="muted">not recorded</span>
                      )}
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
                href={withParams("/console/insights/requests", params, {
                  offset: String(Math.max(0, offset - PAGE_SIZE)),
                })}
              >
                ← Previous
              </Link>
            ) : (
              <span />
            )}
            {offset + PAGE_SIZE < list.total ? (
              <Link
                className="btn btn-quiet"
                href={withParams("/console/insights/requests", params, {
                  offset: String(offset + PAGE_SIZE),
                })}
              >
                Next →
              </Link>
            ) : null}
          </nav>
        </>
      )}
    </>
  );
}

export default function RequestsPage({
  searchParams,
}: PageProps<"/console/insights/requests">) {
  return (
    <>
      <PageHeader
        title="Decision Explorer"
        description="Every governed request: where it was routed, why, what was tried, and what it cost."
      />
      <Suspense fallback={<TableSkeleton rows={8} />}>
        <Requests searchParams={searchParams} />
      </Suspense>
    </>
  );
}
