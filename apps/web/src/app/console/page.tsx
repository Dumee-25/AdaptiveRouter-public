import type { Metadata } from "next";
import Link from "next/link";
import { connection } from "next/server";
import { Suspense, type ReactNode } from "react";

import { LiveRefresh } from "@/components/client/live-refresh";
import { Alerts, SpendTiles } from "@/components/insights";
import { StatTile, Tiles } from "@/components/insights-charts";
import { ServiceStatusCard } from "@/components/ServiceStatusCard";
import {
  EmptyState,
  Facts,
  Mono,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import { publicGatewayUrl } from "@/lib/config";
import type {
  AliasList,
  DeploymentList,
  KeyList,
  OverviewOut,
  PolicyList,
  ProviderList,
} from "@/lib/control-api.types";
import {
  attempt,
  call,
  currentTime,
  requireConsoleContext,
  type Attempt,
} from "@/lib/dal";
import { formatDuration, formatTimestamp, plural } from "@/lib/format";
import { formatCount, formatPercent, rangeOf, sinceFor } from "@/lib/insights";
import { PERMISSIONS } from "@/lib/permissions";
import { getServiceStatuses } from "@/lib/service-status";

export const metadata: Metadata = { title: "Overview" };

/** done: true/false from real data; null when it can't be known (not permitted, or the API failed). */
interface Step {
  title: string;
  done: boolean | null;
  detail: string;
  href: string | null;
}

function mark(done: boolean | null): { symbol: string; label: string } {
  if (done === true) return { symbol: "✓", label: "Done" };
  if (done === false) return { symbol: "○", label: "To do" };
  return { symbol: "?", label: "Unknown" };
}

function unknown(result: Attempt<unknown> | null): string {
  return result === null
    ? "Your role cannot see this."
    : "Could not be loaded just now.";
}

async function Checklist() {
  const context = await requireConsoleContext();
  const orgId = context.membership.organization_id;
  const project = context.project;
  const projectBase = project ? `/api/v1/projects/${project.id}` : null;

  const [providers, deployments, aliases, keys, policies] = await Promise.all([
    context.can(PERMISSIONS.providersRead)
      ? attempt(() =>
          call<ProviderList>(context.session, "/api/v1/providers", {
            query: { organization_id: orgId, limit: 100 },
          }),
        )
      : null,
    context.can(PERMISSIONS.deploymentsRead)
      ? attempt(() =>
          call<DeploymentList>(context.session, "/api/v1/deployments", {
            query: { organization_id: orgId, limit: 100 },
          }),
        )
      : null,
    projectBase && context.can(PERMISSIONS.deploymentsRead)
      ? attempt(() =>
          call<AliasList>(context.session, `${projectBase}/aliases`),
        )
      : null,
    projectBase && context.can(PERMISSIONS.keysRead)
      ? attempt(() =>
          call<KeyList>(context.session, `${projectBase}/keys`, {
            query: { status: "active", limit: 1 },
          }),
        )
      : null,
    projectBase && context.can(PERMISSIONS.policiesRead)
      ? attempt(() =>
          call<PolicyList>(context.session, `${projectBase}/policies`),
        )
      : null,
  ]);

  const verified = providers?.ok
    ? providers.value.data.filter((p) => p.status === "active").length
    : null;
  const steps: Step[] = [
    {
      title: "Create a project",
      done: project !== null,
      detail: project
        ? `Working in “${project.name}” (${project.environment}).`
        : "A project holds an application's keys, aliases and policies.",
      href: context.can(PERMISSIONS.projectsRead) ? "/console/projects" : null,
    },
    {
      title: "Connect and verify a provider",
      done: providers?.ok ? verified! > 0 : null,
      detail: providers?.ok
        ? `${plural(providers.value.total, "provider account")}, ${verified} verified.`
        : unknown(providers),
      href: context.can(PERMISSIONS.providersRead)
        ? "/console/providers"
        : null,
    },
    {
      title: "Add a deployment",
      done: deployments?.ok ? deployments.value.total > 0 : null,
      detail: deployments?.ok
        ? `${plural(deployments.value.total, "deployment")} in this organization.`
        : unknown(deployments),
      href: context.can(PERMISSIONS.deploymentsRead)
        ? "/console/deployments"
        : null,
    },
    {
      title: "Map a model alias in this project",
      done:
        project === null
          ? false
          : aliases?.ok
            ? aliases.value.data.length > 0
            : null,
      detail: project
        ? aliases?.ok
          ? `${plural(aliases.value.data.length, "alias", "aliases")} in this project.`
          : unknown(aliases)
        : "Needs a project.",
      href:
        project && context.can(PERMISSIONS.deploymentsRead)
          ? "/console/aliases"
          : null,
    },
    {
      title: "Publish a routing policy and make it the default",
      done:
        project === null
          ? false
          : policies?.ok
            ? policies.value.default_policy !== null
            : null,
      detail: project
        ? policies?.ok
          ? policies.value.default_policy
            ? `“${policies.value.default_policy}” is the default policy.`
            : `${plural(policies.value.data.length, "policy", "policies")} published; none is the default.`
          : unknown(policies)
        : "Needs a project.",
      href:
        project && context.can(PERMISSIONS.policiesRead)
          ? "/console/policies"
          : null,
    },
    {
      title: "Create an API key for your application",
      done: project === null ? false : keys?.ok ? keys.value.total > 0 : null,
      detail: project
        ? keys?.ok
          ? `${plural(keys.value.total, "active key")}.`
          : unknown(keys)
        : "Needs a project.",
      href:
        project && context.can(PERMISSIONS.keysRead) ? "/console/keys" : null,
    },
  ];

  return (
    <Panel
      title="Set up routing"
      description="What exists in this organization and project right now, read from the control API."
    >
      <ol className="steps">
        {steps.map((step) => {
          const state = mark(step.done);
          return (
            <li key={step.title} data-done={String(step.done)}>
              <span className="step-mark" aria-hidden="true">
                {state.symbol}
              </span>
              <div>
                <p className="step-title">
                  {step.href ? (
                    <Link href={step.href}>{step.title}</Link>
                  ) : (
                    step.title
                  )}
                  <span className="sr-only"> — {state.label}</span>
                </p>
                <p className="muted">{step.detail}</p>
              </div>
            </li>
          );
        })}
      </ol>
    </Panel>
  );
}

/** The last 24 hours, read from the gateway's records through Insights. */
async function Traffic() {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.insightsRead)) return null;
  const now = await currentTime();
  const result = await attempt(() =>
    call<OverviewOut>(
      context.session,
      `/api/v1/organizations/${context.membership.organization_id}/insights/overview`,
      { query: { since: sinceFor(rangeOf("24h"), now) } },
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const o = result.value;
  return (
    <Panel
      title="Last 24 hours"
      description="Every request this organization sent through the gateway, from its records."
      actions={<Link href="/console/insights">Traffic and latency →</Link>}
    >
      <LiveRefresh
        intervalSeconds={30}
        readAt={formatTimestamp(o.generated_at)}
      />
      <Alerts alerts={o.alerts} />
      {o.requests.total === 0 ? (
        <EmptyState title="No data: no requests yet in the last 24 hours">
          Finish the steps below, then call the gateway with one of your keys:
          each request appears here with where it was routed, why, and what it
          cost.
        </EmptyState>
      ) : (
        <Tiles>
          <StatTile label="Requests" value={formatCount(o.requests.total)} />
          <StatTile
            label="Success rate"
            value={formatPercent(o.requests.success_rate_percent)}
          />
          <StatTile
            label="Duration p95"
            value={formatDuration(o.latency.request_duration.p95_ms)}
            note="Measured, succeeded requests"
          />
          <StatTile
            label="Fell back"
            value={formatCount(o.attempts.requests_with_fallback)}
            note={`${formatCount(o.attempts.skipped)} targets skipped`}
          />
          {o.spend && o.tokens ? (
            <SpendTiles spend={o.spend} tokens={o.tokens} />
          ) : null}
        </Tiles>
      )}
    </Panel>
  );
}

async function Context() {
  const context = await requireConsoleContext();
  const { membership, project } = context;
  const rows: Array<readonly [string, ReactNode]> = [
    ["Organization", membership.organization_name],
    ["Your role", membership.role],
    [
      "Project",
      project ? `${project.name} (${project.environment})` : "none yet",
    ],
  ];
  if (project) {
    rows.push([
      "Task classes",
      project.task_classes.map((t) => <Mono key={t}>{t}</Mono>),
    ]);
  }
  return <Facts items={rows} />;
}

async function PlatformHealth() {
  await connection(); // health is never part of the prerendered shell
  const statuses = await getServiceStatuses();
  return (
    <ul className="status-list">
      {statuses.map((status) => (
        <li key={status.id}>
          <ServiceStatusCard status={status} />
        </li>
      ))}
    </ul>
  );
}

function Quickstart() {
  return (
    <Panel
      title="Call the gateway"
      description="An example: the gateway speaks the OpenAI Chat Completions format, so an OpenAI client works with a new base URL and one of your keys."
    >
      <Suspense fallback={<TableSkeleton rows={2} />}>
        <QuickstartCommand />
      </Suspense>
    </Panel>
  );
}

async function QuickstartCommand() {
  await connection(); // the gateway address is read when the page is requested
  const base = publicGatewayUrl();
  return (
    <pre className="code" aria-label="Example request">
      {`curl ${base}/v1/chat/completions \\
  -H "Authorization: Bearer <your API key>" \\
  -H "Content-Type: application/json" \\
  -d '{"model": "tenax/auto", "messages": [{"role": "user", "content": "Say hello."}]}'`}
    </pre>
  );
}

export default function ConsoleHome() {
  return (
    <>
      <PageHeader
        title="Overview"
        description="Where this organization stands, and what to do next."
      />
      <Panel>
        <Suspense fallback={<TableSkeleton rows={3} />}>
          <Context />
        </Suspense>
      </Panel>
      <Suspense fallback={<TableSkeleton rows={3} />}>
        <Traffic />
      </Suspense>
      <Suspense fallback={<TableSkeleton rows={6} />}>
        <Checklist />
      </Suspense>
      <Quickstart />
      <Panel
        title="Platform health"
        description="Live readiness of the services behind the console."
      >
        <Suspense fallback={<TableSkeleton rows={2} />}>
          <PlatformHealth />
        </Suspense>
      </Panel>
    </>
  );
}
