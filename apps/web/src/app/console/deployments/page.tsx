import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import {
  Badge,
  Denied,
  EmptyState,
  Mono,
  PageHeader,
  Problem,
  Tag,
  TableSkeleton,
} from "@/components/ui";
import type { DeploymentOut, ProviderOut } from "@/lib/control-api.types";
import {
  attempt,
  currentTime,
  fetchAll,
  requireConsoleContext,
} from "@/lib/dal";
import { formatPrice, formatRelative } from "@/lib/format";
import { PERMISSIONS } from "@/lib/permissions";
import { deploymentStatus, healthStatus } from "@/lib/status";

export const metadata: Metadata = { title: "Deployments" };

function capabilityTags(capabilities: Record<string, boolean>) {
  const on = Object.entries(capabilities)
    .filter(([, supported]) => supported)
    .map(([name]) => name.replace(/_/g, " "));
  if (on.length === 0) return <span className="muted">none declared</span>;
  return (
    <span className="tags">
      {on.map((name) => (
        <Tag key={name}>{name}</Tag>
      ))}
    </span>
  );
}

async function Deployments() {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.deploymentsRead)) {
    return <Denied what="see this organization's deployments" />;
  }
  const orgId = context.membership.organization_id;
  const [deployments, providers] = await Promise.all([
    attempt(() =>
      fetchAll<DeploymentOut>(context.session, "/api/v1/deployments", {
        organization_id: orgId,
      }),
    ),
    // The provider's state decides whether a deployment can be routed to.
    context.can(PERMISSIONS.providersRead)
      ? attempt(() =>
          fetchAll<ProviderOut>(context.session, "/api/v1/providers", {
            organization_id: orgId,
          }),
        )
      : null,
  ]);
  if (!deployments.ok) return <Problem error={deployments.error} />;

  const providerState = new Map<string, string>(
    providers?.ok ? providers.value.map((p) => [p.id, p.status]) : [],
  );
  const rows = deployments.value;

  if (rows.length === 0) {
    return (
      <EmptyState
        title="No deployments yet"
        action={
          context.can(PERMISSIONS.deploymentsManage) ? (
            <Link href="/console/deployments/new" className="btn btn-primary">
              Add a deployment
            </Link>
          ) : null
        }
      >
        A deployment describes one model on one provider account: what it is
        called there, what it can do, where it runs and what it costs. Policies
        route among deployments through your project&apos;s aliases.
      </EmptyState>
    );
  }

  const now = await currentTime();
  return (
    <div className="table-wrap">
      <table className="data">
        <caption className="sr-only">Deployments</caption>
        <thead>
          <tr>
            <th scope="col">Deployment</th>
            <th scope="col">Model</th>
            <th scope="col">Can do</th>
            <th scope="col">Region</th>
            <th scope="col" className="num">
              Price per 1M tokens
            </th>
            <th scope="col">Status</th>
            <th scope="col">Last check</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((deployment) => (
            <tr key={deployment.id}>
              <th scope="row">
                <Link href={`/console/deployments/${deployment.id}`}>
                  {deployment.name}
                </Link>
                <span className="row-sub">
                  {deployment.provider_name} · {deployment.vendor}
                </span>
              </th>
              <td>
                <Mono>{deployment.model_id}</Mono>
              </td>
              <td>{capabilityTags(deployment.capabilities)}</td>
              <td>
                {deployment.region ?? <span className="muted">unknown</span>}
                {deployment.region && !deployment.region_verified ? (
                  <span className="row-sub">not verified</span>
                ) : null}
              </td>
              <td className="num">
                {deployment.rate_card ? (
                  <>
                    {formatPrice(deployment.rate_card.input_per_million)} in /{" "}
                    {formatPrice(deployment.rate_card.output_per_million)} out
                    <span className="row-sub">
                      {deployment.rate_card.verified ? "checked" : "declared"}
                    </span>
                  </>
                ) : (
                  <span className="muted">no price</span>
                )}
              </td>
              <td>
                <Badge
                  presentation={deploymentStatus(
                    deployment.enabled,
                    providerState.get(deployment.provider_account_id) ??
                      "active",
                  )}
                />
              </td>
              <td>
                <Badge presentation={healthStatus(deployment.last_health)} />
                {deployment.last_health ? (
                  <span className="row-sub">
                    {formatRelative(deployment.last_health.checked_at, now)}
                  </span>
                ) : null}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

async function AddButton() {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.deploymentsManage)) return null;
  return (
    <Link href="/console/deployments/new" className="btn btn-primary">
      Add a deployment
    </Link>
  );
}

export default function DeploymentsPage() {
  return (
    <>
      <PageHeader
        title="Deployments"
        description="The models you have connected: what each can do, where it runs and what it costs. Nothing is assumed about a model beyond what is declared here."
        actions={
          <Suspense fallback={null}>
            <AddButton />
          </Suspense>
        }
      />
      <Suspense fallback={<TableSkeleton rows={5} />}>
        <Deployments />
      </Suspense>
    </>
  );
}
