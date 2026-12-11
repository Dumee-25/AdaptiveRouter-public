import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Suspense } from "react";

import {
  deleteProvider,
  renameProvider,
  rotateCredential,
  setProviderStatus,
  verifyProvider,
} from "@/app/console/actions/providers";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { ConfirmAction } from "@/components/client/confirm-action";
import {
  Badge,
  Denied,
  Facts,
  Field,
  Mono,
  Notice,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import { ApiError } from "@/lib/api-client";
import type { DeploymentOut, ProviderOut } from "@/lib/control-api.types";
import {
  attempt,
  call,
  currentTime,
  fetchAll,
  requireConsoleContext,
} from "@/lib/dal";
import { formatRelative, formatTimestamp } from "@/lib/format";
import { PERMISSIONS } from "@/lib/permissions";
import { providerTypeLabel } from "@/lib/provider-types";
import {
  deploymentStatus,
  describeFailure,
  providerStatus,
} from "@/lib/status";

export const metadata: Metadata = { title: "Provider" };

async function Detail({
  params,
}: {
  params: PageProps<"/console/providers/[id]">["params"];
}) {
  const { id } = await params;
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.providersRead)) {
    return <Denied what="see this provider" />;
  }
  const manage = context.can(PERMISSIONS.providersManage);

  const result = await attempt(() =>
    call<ProviderOut>(context.session, `/api/v1/providers/${id}`),
  );
  if (!result.ok) {
    if (result.error instanceof ApiError && result.error.status === 404)
      notFound();
    return <Problem error={result.error} />;
  }
  const provider = result.value;
  const deployments = await attempt(() =>
    context.can(PERMISSIONS.deploymentsRead)
      ? fetchAll<DeploymentOut>(context.session, "/api/v1/deployments", {
          organization_id: provider.organization_id,
        })
      : Promise.resolve<DeploymentOut[]>([]),
  );
  const using = deployments.ok
    ? deployments.value.filter((d) => d.provider_account_id === provider.id)
    : [];
  const status = providerStatus(provider.status);
  const now = await currentTime();

  return (
    <>
      <PageHeader
        title={provider.name}
        description={
          <>
            <Link href="/console/providers">Providers</Link> · {provider.vendor}
          </>
        }
        actions={<Badge presentation={status} />}
      />

      {provider.status === "failed" ? (
        <Notice tone="bad" title="The last check failed">
          {describeFailure(provider.last_error)} Nothing is routed to this
          provider&apos;s models until it passes.
        </Notice>
      ) : null}
      {provider.status === "pending" ? (
        <Notice tone="warn" title="Not verified yet">
          Models on this account are not used for routing until a check passes.
        </Notice>
      ) : null}

      <Panel title="Details">
        <Facts
          items={[
            ["Endpoint", <Mono key="u">{provider.base_url}</Mono>],
            ["API style", providerTypeLabel(provider.provider_type)],
            [
              "Credential",
              provider.has_credential ? (
                <>
                  <Mono>{provider.credential_hint ?? "stored"}</Mono>{" "}
                  <span className="muted">
                    (sealed
                    {provider.credential_key_id
                      ? `, key ${provider.credential_key_id}`
                      : ""}
                    )
                  </span>
                </>
              ) : (
                "none (a server that needs no key)"
              ),
            ],
            [
              "Credential changed",
              provider.credential_rotated_at
                ? formatRelative(provider.credential_rotated_at, now)
                : "never",
            ],
            [
              "Last verified",
              provider.last_verified_at
                ? `${formatTimestamp(provider.last_verified_at)} (${formatRelative(provider.last_verified_at, now)})`
                : "never",
            ],
            ["Added", formatTimestamp(provider.created_at)],
          ]}
        />
      </Panel>

      {manage ? (
        <>
          <Panel
            title="Verify"
            description="The gateway opens the stored credential and lists the provider's models. It costs nothing and sends no prompts."
          >
            <ActionForm
              action={verifyProvider.bind(null, provider.id)}
              resetOnSuccess={false}
            >
              <div className="btn-row">
                <SubmitButton
                  pendingLabel="Checking…"
                  disabled={provider.status === "disabled"}
                >
                  Verify now
                </SubmitButton>
                {provider.status === "disabled" ? (
                  <span className="muted">Enable the account first.</span>
                ) : null}
              </div>
            </ActionForm>
          </Panel>

          <Panel
            title="Replace the credential"
            description="Takes effect from the next request, with no restart. The old credential is discarded. Verify afterwards."
          >
            <ActionForm
              action={rotateCredential.bind(null, provider.id)}
              className="form"
            >
              <Field label="New API key" htmlFor="secret">
                <input
                  id="secret"
                  name="secret"
                  type="password"
                  required
                  autoComplete="off"
                  maxLength={4096}
                  spellCheck={false}
                />
              </Field>
              <div className="btn-row">
                <SubmitButton pendingLabel="Replacing…">
                  Replace credential
                </SubmitButton>
              </div>
            </ActionForm>
          </Panel>

          <Panel title="Name">
            <ActionForm
              action={renameProvider.bind(null, provider.id)}
              className="form form-inline"
            >
              <Field label="Name" htmlFor="rename">
                <input
                  id="rename"
                  name="name"
                  required
                  maxLength={100}
                  defaultValue={provider.name}
                />
              </Field>
              <div className="btn-row">
                <SubmitButton pendingLabel="Saving…" variant="secondary">
                  Rename
                </SubmitButton>
              </div>
            </ActionForm>
          </Panel>
        </>
      ) : null}

      <Panel
        title="Deployments on this account"
        description="The models served through it."
        actions={
          context.can(PERMISSIONS.deploymentsManage) ? (
            <Link href="/console/deployments/new" className="btn btn-secondary">
              Add a deployment
            </Link>
          ) : null
        }
      >
        {using.length === 0 ? (
          <p className="muted">None yet.</p>
        ) : (
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">
                Deployments on {provider.name}
              </caption>
              <thead>
                <tr>
                  <th scope="col">Deployment</th>
                  <th scope="col">Model</th>
                  <th scope="col">Status</th>
                </tr>
              </thead>
              <tbody>
                {using.map((deployment) => (
                  <tr key={deployment.id}>
                    <th scope="row">
                      <Link href={`/console/deployments/${deployment.id}`}>
                        {deployment.name}
                      </Link>
                    </th>
                    <td>
                      <Mono>{deployment.model_id}</Mono>
                    </td>
                    <td>
                      <Badge
                        presentation={deploymentStatus(
                          deployment.enabled,
                          provider.status,
                        )}
                      />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {manage ? (
        <Panel
          title="Disable or delete"
          description="Disabling keeps everything but stops routing to this account. Deleting removes the account and its credential for good."
        >
          <div className="row-actions">
            {provider.status === "disabled" ? (
              <ConfirmAction
                label="Enable"
                confirmLabel="Enable"
                variant="primary"
                prompt="Enable this account? It needs verifying again before models on it are used."
                action={setProviderStatus.bind(null, provider.id, "pending")}
              />
            ) : (
              <ConfirmAction
                label="Disable"
                confirmLabel="Disable"
                prompt="Disable this account? Requests will no longer be routed to its models."
                action={setProviderStatus.bind(null, provider.id, "disabled")}
              />
            )}
            <ConfirmAction
              label="Delete…"
              confirmLabel="Delete this account"
              prompt={
                <>
                  Delete <strong>{provider.name}</strong> and its stored
                  credential? This cannot be undone. Its deployments must be
                  deleted first.
                </>
              }
              action={deleteProvider.bind(null, provider.id)}
            />
          </div>
        </Panel>
      ) : null}
    </>
  );
}

export default function ProviderPage(
  props: PageProps<"/console/providers/[id]">,
) {
  return (
    <Suspense fallback={<TableSkeleton rows={5} />}>
      <Detail params={props.params} />
    </Suspense>
  );
}
