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
  TableSkeleton,
} from "@/components/ui";
import type { ProviderOut } from "@/lib/control-api.types";
import {
  attempt,
  currentTime,
  fetchAll,
  requireConsoleContext,
} from "@/lib/dal";
import { formatRelative, formatTimestamp } from "@/lib/format";
import { PERMISSIONS } from "@/lib/permissions";
import { describeFailure, providerStatus } from "@/lib/status";

export const metadata: Metadata = { title: "Providers" };

async function Providers() {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.providersRead)) {
    return <Denied what="see this organization's providers" />;
  }
  const result = await attempt(() =>
    fetchAll<ProviderOut>(context.session, "/api/v1/providers", {
      organization_id: context.membership.organization_id,
    }),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const providers = result.value;

  if (providers.length === 0) {
    return (
      <EmptyState
        title="No providers connected"
        action={
          context.can(PERMISSIONS.providersManage) ? (
            <Link href="/console/providers/new" className="btn btn-primary">
              Add a provider
            </Link>
          ) : null
        }
      >
        A provider account is a place models are served from, with the
        credential Tenax uses to call it. Add one, verify it, then describe the
        models it serves as deployments.
      </EmptyState>
    );
  }

  const now = await currentTime();
  return (
    <div className="table-wrap">
      <table className="data">
        <caption className="sr-only">Provider accounts</caption>
        <thead>
          <tr>
            <th scope="col">Provider</th>
            <th scope="col">Endpoint</th>
            <th scope="col">Status</th>
            <th scope="col">Credential</th>
            <th scope="col">Last verified</th>
          </tr>
        </thead>
        <tbody>
          {providers.map((provider) => (
            <tr key={provider.id}>
              <th scope="row">
                <Link href={`/console/providers/${provider.id}`}>
                  {provider.name}
                </Link>
                <span className="row-sub">{provider.vendor}</span>
              </th>
              <td>
                <Mono>{provider.base_url}</Mono>
              </td>
              <td>
                <Badge presentation={providerStatus(provider.status)} />
                {provider.status === "failed" && provider.last_error ? (
                  <span className="row-sub">
                    {describeFailure(provider.last_error)}
                  </span>
                ) : null}
              </td>
              <td>
                {provider.has_credential ? (
                  <Mono>{provider.credential_hint ?? "stored"}</Mono>
                ) : (
                  <span className="muted">none</span>
                )}
              </td>
              <td title={formatTimestamp(provider.last_verified_at)}>
                {provider.last_verified_at
                  ? formatRelative(provider.last_verified_at, now)
                  : "never"}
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
  if (!context.can(PERMISSIONS.providersManage)) return null;
  return (
    <Link href="/console/providers/new" className="btn btn-primary">
      Add a provider
    </Link>
  );
}

export default function ProvidersPage() {
  return (
    <>
      <PageHeader
        title="Providers"
        description="Accounts Tenax calls on your behalf. Credentials are sealed when saved and never shown again; only the gateway can use them."
        actions={
          <Suspense fallback={null}>
            <AddButton />
          </Suspense>
        }
      />
      <Suspense fallback={<TableSkeleton />}>
        <Providers />
      </Suspense>
    </>
  );
}
