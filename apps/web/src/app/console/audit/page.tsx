import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import {
  Denied,
  EmptyState,
  Field,
  Mono,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { AuditEventList } from "@/lib/control-api.types";
import { attempt, call, currentTime, requireConsoleContext } from "@/lib/dal";
import { formatRelative, formatTimestamp, plural } from "@/lib/format";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Audit log" };

const PAGE_SIZE = 50;

const AREAS = [
  ["", "Everything"],
  ["provider.", "Providers and credentials"],
  ["deployment.", "Deployments"],
  ["alias.", "Model aliases"],
  ["key.", "API keys"],
  ["policy.", "Routing policies"],
  ["project.", "Projects"],
  ["member.", "Team"],
  ["auth.", "Sign-in security"],
] as const;

/** Event metadata is identifiers and versions, already redacted; show it compactly. */
function summarise(metadata: Record<string, unknown>): string {
  const parts = Object.entries(metadata)
    .filter(
      ([, value]) => value !== null && value !== undefined && value !== "",
    )
    .map(([key, value]) => {
      const text = typeof value === "string" ? value : JSON.stringify(value);
      return `${key}: ${text.length > 60 ? `${text.slice(0, 57)}…` : text}`;
    });
  return parts.join(" · ");
}

function intOf(value: string | string[] | undefined, fallback: number): number {
  if (typeof value !== "string" || !/^\d{1,6}$/.test(value)) return fallback;
  return Number.parseInt(value, 10);
}

async function Audit({
  searchParams,
}: {
  searchParams: PageProps<"/console/audit">["searchParams"];
}) {
  const query = await searchParams;
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.auditRead))
    return <Denied what="read the audit log" />;

  const area = AREAS.find(([prefix]) => prefix === query.area)?.[0] ?? "";
  const project =
    typeof query.project === "string" &&
    context.projects.some((p) => p.id === query.project)
      ? query.project
      : "";
  const offset = intOf(query.offset, 0);

  const result = await attempt(() =>
    call<AuditEventList>(
      context.session,
      `/api/v1/organizations/${context.membership.organization_id}/audit-events`,
      {
        query: {
          limit: PAGE_SIZE,
          offset,
          project_id: project === "" ? undefined : project,
          event_prefix: area === "" ? undefined : area,
        },
      },
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const { data: events, total } = result.value;
  const now = await currentTime();

  const page = (to: number) => {
    const params = new URLSearchParams();
    if (area) params.set("area", area);
    if (project) params.set("project", project);
    if (to > 0) params.set("offset", String(to));
    const text = params.toString();
    return text ? `/console/audit?${text}` : "/console/audit";
  };

  return (
    <>
      <Panel title="Filter">
        <form method="get" className="form form-inline">
          <Field label="Area" htmlFor="area">
            <select id="area" name="area" defaultValue={area}>
              {AREAS.map(([prefix, label]) => (
                <option key={label} value={prefix}>
                  {label}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Project" htmlFor="project">
            <select id="project" name="project" defaultValue={project}>
              <option value="">Any project</option>
              {context.projects.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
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
      </Panel>

      {events.length === 0 ? (
        <EmptyState title="Nothing recorded for this filter" />
      ) : (
        <>
          <p className="muted">
            {plural(total, "event")}, newest first. Entries hold identifiers and
            versions, never secrets or request content.
          </p>
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">Audit events</caption>
              <thead>
                <tr>
                  <th scope="col">When</th>
                  <th scope="col">Who</th>
                  <th scope="col">What</th>
                  <th scope="col">Detail</th>
                </tr>
              </thead>
              <tbody>
                {events.map((event) => (
                  <tr key={event.id}>
                    <td title={formatTimestamp(event.occurred_at)}>
                      {formatRelative(event.occurred_at, now)}
                      <span className="row-sub">
                        {formatTimestamp(event.occurred_at)}
                      </span>
                    </td>
                    <td>{event.actor_label ?? event.actor}</td>
                    <td>
                      <Mono>{event.event}</Mono>
                      <span className="row-sub">
                        {event.subject}
                        {event.project_name ? ` · ${event.project_name}` : ""}
                      </span>
                    </td>
                    <td className="muted">{summarise(event.metadata)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <nav aria-label="Pages" className="pager">
            {offset > 0 ? (
              <Link
                className="btn btn-quiet"
                href={page(Math.max(0, offset - PAGE_SIZE))}
              >
                ← Newer
              </Link>
            ) : (
              <span />
            )}
            {offset + PAGE_SIZE < total ? (
              <Link className="btn btn-quiet" href={page(offset + PAGE_SIZE)}>
                Older →
              </Link>
            ) : null}
          </nav>
        </>
      )}
    </>
  );
}

export default function AuditPage({
  searchParams,
}: PageProps<"/console/audit">) {
  return (
    <>
      <PageHeader
        title="Audit log"
        description="Who changed what in this organization: credentials, keys, policies, access."
      />
      <Suspense fallback={<TableSkeleton rows={6} />}>
        <Audit searchParams={searchParams} />
      </Suspense>
    </>
  );
}
