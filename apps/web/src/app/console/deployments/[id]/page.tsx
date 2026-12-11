import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Suspense } from "react";

import {
  deleteDeployment,
  setDeploymentEnabled,
  updateDeployment,
} from "@/app/console/actions/deployments";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { ConfirmAction } from "@/components/client/confirm-action";
import { DeploymentFields } from "@/components/deployment-fields";
import {
  Badge,
  Denied,
  Facts,
  Mono,
  PageHeader,
  Panel,
  Problem,
  Tag,
  TableSkeleton,
} from "@/components/ui";
import { ApiError } from "@/lib/api-client";
import type {
  DeploymentOut,
  HealthHistory,
  ProviderOut,
} from "@/lib/control-api.types";
import {
  attempt,
  call,
  currentTime,
  fetchAll,
  requireConsoleContext,
} from "@/lib/dal";
import {
  formatDuration,
  formatPrice,
  formatRelative,
  formatTimestamp,
} from "@/lib/format";
import { PERMISSIONS } from "@/lib/permissions";
import { deploymentStatus, describeFailure, healthStatus } from "@/lib/status";

export const metadata: Metadata = { title: "Deployment" };

function timeoutText(seconds: number | null | undefined): string {
  return seconds === null || seconds === undefined
    ? "gateway default"
    : `${seconds} s`;
}

async function Detail({
  params,
}: {
  params: PageProps<"/console/deployments/[id]">["params"];
}) {
  const { id } = await params;
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.deploymentsRead)) {
    return <Denied what="see this deployment" />;
  }
  const manage = context.can(PERMISSIONS.deploymentsManage);

  const result = await attempt(() =>
    call<DeploymentOut>(context.session, `/api/v1/deployments/${id}`),
  );
  if (!result.ok) {
    if (result.error instanceof ApiError && result.error.status === 404)
      notFound();
    return <Problem error={result.error} />;
  }
  const deployment = result.value;

  const [health, providers] = await Promise.all([
    attempt(() =>
      call<HealthHistory>(context.session, `/api/v1/deployments/${id}/health`, {
        query: { limit: 20 },
      }),
    ),
    manage || context.can(PERMISSIONS.providersRead)
      ? attempt(() =>
          fetchAll<ProviderOut>(context.session, "/api/v1/providers", {
            organization_id: deployment.organization_id,
          }),
        )
      : null,
  ]);
  const provider = providers?.ok
    ? providers.value.find((p) => p.id === deployment.provider_account_id)
    : undefined;
  const status = deploymentStatus(
    deployment.enabled,
    provider?.status ?? "active",
  );
  const now = await currentTime();
  const rate = deployment.rate_card;
  const latency = deployment.latency_prior;

  return (
    <>
      <PageHeader
        title={deployment.name}
        description={
          <>
            <Link href="/console/deployments">Deployments</Link> · on{" "}
            {provider ? (
              <Link href={`/console/providers/${provider.id}`}>
                {deployment.provider_name}
              </Link>
            ) : (
              deployment.provider_name
            )}
          </>
        }
        actions={<Badge presentation={status} />}
      />

      <Panel title="Details">
        <Facts
          items={[
            ["Model", <Mono key="m">{deployment.model_id}</Mono>],
            [
              "Can do",
              Object.entries(deployment.capabilities).some(([, on]) => on) ? (
                <span className="tags">
                  {Object.entries(deployment.capabilities)
                    .filter(([, on]) => on)
                    .map(([name]) => (
                      <Tag key={name}>{name.replace(/_/g, " ")}</Tag>
                    ))}
                </span>
              ) : (
                "nothing declared"
              ),
            ],
            ["Capability version", String(deployment.capability_version)],
            [
              "Context window",
              deployment.context_window
                ? `${deployment.context_window.toLocaleString("en-US")} tokens`
                : "unknown",
            ],
            [
              "Output limit",
              deployment.max_output_tokens
                ? `${deployment.max_output_tokens.toLocaleString("en-US")} tokens`
                : "unknown",
            ],
            [
              "Region",
              deployment.region
                ? `${deployment.region}${deployment.region_verified ? " (verified)" : " (not verified)"}`
                : "unknown",
            ],
            [
              "Price per million tokens",
              rate
                ? `${formatPrice(rate.input_per_million, rate.currency)} in, ${formatPrice(rate.output_per_million, rate.currency)} out (${rate.verified ? "checked" : "declared"} · ${
                    rate.source === "provider_list_price"
                      ? "list price"
                      : "entered by an administrator"
                  } · from ${rate.valid_from})`
                : "no price declared",
            ],
            [
              "Expected speed",
              latency
                ? `${formatDuration(Number(latency.ttfb_ms))} to first byte, ${String(latency.ms_per_output_token)} ms per output token (${latency.verified ? "measured" : "declared"})`
                : "not declared",
            ],
            [
              "Expected reliability",
              deployment.reliability_prior === null
                ? "not declared"
                : `${deployment.reliability_prior}`,
            ],
            [
              "Timeouts",
              `connect ${timeoutText(deployment.timeouts.connect_seconds)} · first byte ${timeoutText(deployment.timeouts.first_byte_seconds)} · idle ${timeoutText(deployment.timeouts.stream_idle_seconds)} · deadline ${timeoutText(deployment.timeouts.request_deadline_seconds)}`,
            ],
            [
              "Capacity",
              `${
                deployment.max_concurrency
                  ? `${deployment.max_concurrency.toLocaleString("en-US")} calls at once`
                  : "the gateway's default concurrency"
              } · ${
                deployment.rate_limit_rpm
                  ? `${deployment.rate_limit_rpm.toLocaleString("en-US")} requests per minute`
                  : "no request rate limit declared"
              }`,
            ],
            ["Added", formatTimestamp(deployment.created_at)],
            ["Last changed", formatTimestamp(deployment.updated_at)],
          ]}
        />
      </Panel>

      <Panel
        title="Health"
        description="Recorded each time the provider account is verified. Continuous monitoring and circuit breakers arrive with the resilience work."
      >
        {!health.ok ? (
          <Problem error={health.error} />
        ) : health.value.samples.length === 0 ? (
          <p className="muted">
            No checks yet. Verify the provider account to record one.
          </p>
        ) : (
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">Recent health checks</caption>
              <thead>
                <tr>
                  <th scope="col">When</th>
                  <th scope="col">Result</th>
                  <th scope="col" className="num">
                    Answered in
                  </th>
                </tr>
              </thead>
              <tbody>
                {health.value.samples.map((sample) => (
                  <tr key={sample.checked_at}>
                    <td title={formatTimestamp(sample.checked_at)}>
                      {formatRelative(sample.checked_at, now)}
                    </td>
                    <td>
                      <Badge presentation={healthStatus(sample)} />
                      {sample.status === "failed" ? (
                        <span className="row-sub">
                          {describeFailure(sample.error_code)}
                        </span>
                      ) : null}
                    </td>
                    <td className="num">{formatDuration(sample.latency_ms)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {manage ? (
        <>
          <ActionForm
            action={updateDeployment.bind(null, deployment.id)}
            className="form-stack"
            resetOnSuccess={false}
          >
            <DeploymentFields
              providers={providers?.ok ? providers.value : []}
              deployment={deployment}
            />
            <div className="btn-row">
              <SubmitButton pendingLabel="Saving…">Save changes</SubmitButton>
            </div>
          </ActionForm>

          <Panel
            title={deployment.enabled ? "Disable" : "Enable"}
            description={
              deployment.enabled
                ? "Stops routing to this deployment without deleting it. Aliases that point at it fall back to their next deployment."
                : "Makes this deployment available for routing again."
            }
          >
            <ConfirmAction
              label={
                deployment.enabled
                  ? "Disable this deployment"
                  : "Enable this deployment"
              }
              confirmLabel={deployment.enabled ? "Disable" : "Enable"}
              variant={deployment.enabled ? "danger" : "primary"}
              prompt={
                deployment.enabled
                  ? "Disable this deployment? Requests will no longer be routed to it."
                  : "Enable this deployment?"
              }
              action={setDeploymentEnabled.bind(
                null,
                deployment.id,
                !deployment.enabled,
              )}
            />
          </Panel>

          <Panel
            title="Delete"
            description="Removes this deployment with its price history, capability history, health checks and quality results. Past routing decisions are kept. A deployment that an alias still uses cannot be deleted: change the alias first."
          >
            <ConfirmAction
              label="Delete…"
              confirmLabel="Delete this deployment"
              prompt={
                <>
                  Delete <strong>{deployment.name}</strong>? This cannot be
                  undone.
                </>
              }
              action={deleteDeployment.bind(null, deployment.id)}
            />
          </Panel>
        </>
      ) : null}
    </>
  );
}

export default function DeploymentPage(
  props: PageProps<"/console/deployments/[id]">,
) {
  return (
    <Suspense fallback={<TableSkeleton rows={6} />}>
      <Detail params={props.params} />
    </Suspense>
  );
}
