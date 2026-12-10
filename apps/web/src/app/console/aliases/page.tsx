import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { deleteAlias, saveAlias } from "@/app/console/actions/aliases";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { ConfirmAction } from "@/components/client/confirm-action";
import {
  Badge,
  Denied,
  EmptyState,
  Field,
  Mono,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import { MAX_TARGETS } from "@/lib/alias-form";
import type {
  AliasList,
  AliasOut,
  DeploymentOut,
  ProviderOut,
} from "@/lib/control-api.types";
import { attempt, call, fetchAll, requireProjectContext } from "@/lib/dal";
import { PERMISSIONS } from "@/lib/permissions";
import { deploymentStatus } from "@/lib/status";

export const metadata: Metadata = { title: "Model aliases" };

const SLOT_LABELS = ["Primary", "Second choice", "Third choice"] as const;

function AliasForm({
  deployments,
  editing,
}: {
  deployments: DeploymentOut[];
  editing: AliasOut | null;
}) {
  const current = editing?.deployments ?? [];
  return (
    <ActionForm
      action={saveAlias}
      className="form"
      resetOnSuccess={editing === null}
    >
      <div className="form-grid">
        <Field
          label="Alias"
          htmlFor="alias"
          hint="What clients send as the model, and what policies list. Lower-case letters, digits, dots, underscores and hyphens."
        >
          <input
            id="alias"
            name="alias"
            required
            maxLength={63}
            defaultValue={editing?.alias}
            readOnly={editing !== null}
            aria-readonly={editing !== null}
            pattern="[a-z0-9][a-z0-9._\-]{0,62}"
            autoComplete="off"
            spellCheck={false}
          />
        </Field>
        <Field
          label="Status"
          htmlFor="status"
          hint="A disabled alias is not routable and is not listed to clients."
        >
          <select
            id="status"
            name="status"
            defaultValue={editing?.status ?? "active"}
          >
            <option value="active">Active</option>
            <option value="disabled">Disabled</option>
          </select>
        </Field>
      </div>
      <div className="form-grid">
        {SLOT_LABELS.slice(0, MAX_TARGETS).map((label, slot) => (
          <Field key={label} label={label} htmlFor={`target_${slot}`}>
            <select
              id={`target_${slot}`}
              name={`target_${slot}`}
              defaultValue={current[slot]?.deployment_id ?? ""}
              required={slot === 0}
            >
              <option value="">
                {slot === 0 ? "Choose a deployment…" : "— none —"}
              </option>
              {deployments.map((deployment) => (
                <option key={deployment.id} value={deployment.id}>
                  {deployment.name} · {deployment.model_id}
                </option>
              ))}
            </select>
          </Field>
        ))}
      </div>
      <p className="hint">
        The first deployment that is enabled, on a verified provider account,
        serves the alias; the others stand in only while it is not usable.
        Retrying a failed request on another deployment arrives with the
        resilience work.
      </p>
      <div className="btn-row">
        <SubmitButton pendingLabel="Saving…">
          {editing ? "Save alias" : "Create alias"}
        </SubmitButton>
        {editing ? (
          <Link href="/console/aliases" className="btn btn-quiet">
            Stop editing
          </Link>
        ) : null}
      </div>
    </ActionForm>
  );
}

async function Aliases({
  searchParams,
}: {
  searchParams: PageProps<"/console/aliases">["searchParams"];
}) {
  const query = await searchParams;
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.deploymentsRead)) {
    return <Denied what="see this project's model aliases" />;
  }
  const manage = context.can(PERMISSIONS.aliasesManage);
  const orgId = context.membership.organization_id;

  const [aliases, deployments, providers] = await Promise.all([
    attempt(() =>
      call<AliasList>(
        context.session,
        `/api/v1/projects/${context.project.id}/aliases`,
      ),
    ),
    attempt(() =>
      fetchAll<DeploymentOut>(context.session, "/api/v1/deployments", {
        organization_id: orgId,
      }),
    ),
    context.can(PERMISSIONS.providersRead)
      ? attempt(() =>
          fetchAll<ProviderOut>(context.session, "/api/v1/providers", {
            organization_id: orgId,
          }),
        )
      : null,
  ]);
  if (!aliases.ok) return <Problem error={aliases.error} />;
  if (!deployments.ok) return <Problem error={deployments.error} />;

  const providerState = new Map<string, string>(
    providers?.ok ? providers.value.map((p) => [p.id, p.status]) : [],
  );
  const stateOf = new Map(
    deployments.value.map((d) => [
      d.id,
      deploymentStatus(
        d.enabled,
        providerState.get(d.provider_account_id) ?? "active",
      ),
    ]),
  );
  const rows = aliases.value.data;
  const wanted = typeof query.edit === "string" ? query.edit : null;
  const editing = rows.find((a) => a.alias === wanted) ?? null;

  return (
    <>
      <Panel
        title={`Aliases in ${context.project.name}`}
        description="The names this project's clients and policies use. Each points at deployments of your organization, in the order they should be tried."
      >
        {rows.length === 0 ? (
          <EmptyState title="No aliases yet">
            Create one below. Policies can only route among aliases, and a
            client can also send an alias as the model to reach it directly.
          </EmptyState>
        ) : (
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">Model aliases</caption>
              <thead>
                <tr>
                  <th scope="col">Alias</th>
                  <th scope="col">Points at, in order</th>
                  <th scope="col">Status</th>
                  {manage ? <th scope="col">Actions</th> : null}
                </tr>
              </thead>
              <tbody>
                {rows.map((alias) => (
                  <tr key={alias.alias}>
                    <th scope="row">
                      <Mono>{alias.alias}</Mono>
                    </th>
                    <td>
                      <ol className="plain-list">
                        {alias.deployments.map((target) => {
                          const state = stateOf.get(target.deployment_id);
                          return (
                            <li key={target.deployment_id}>
                              <Link
                                href={`/console/deployments/${target.deployment_id}`}
                              >
                                {target.deployment_name}
                              </Link>{" "}
                              {state ? <Badge presentation={state} /> : null}
                            </li>
                          );
                        })}
                      </ol>
                    </td>
                    <td>{alias.status === "active" ? "Active" : "Disabled"}</td>
                    {manage ? (
                      <td>
                        <div className="row-actions">
                          <Link
                            href={`/console/aliases?edit=${encodeURIComponent(alias.alias)}`}
                            className="btn btn-quiet btn-small"
                          >
                            Edit
                          </Link>
                          <ConfirmAction
                            label="Remove…"
                            confirmLabel="Remove alias"
                            prompt={
                              <>
                                Remove <strong>{alias.alias}</strong>? Clients
                                that send it as the model will get an
                                unknown-alias error, and policies that list it
                                will stop validating.
                              </>
                            }
                            action={deleteAlias.bind(null, alias.alias)}
                          />
                        </div>
                      </td>
                    ) : null}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {manage ? (
        <Panel
          title={editing ? `Edit “${editing.alias}”` : "Create an alias"}
          description={
            deployments.value.length === 0
              ? undefined
              : "An alias is how this project refers to a model. Policies choose among aliases; applications may also name one directly."
          }
        >
          {deployments.value.length === 0 ? (
            <EmptyState
              title="Add a deployment first"
              action={
                <Link
                  href="/console/deployments/new"
                  className="btn btn-primary"
                >
                  Add a deployment
                </Link>
              }
            >
              An alias points at deployments, so there has to be at least one.
            </EmptyState>
          ) : (
            <AliasForm
              key={editing?.alias ?? "new"}
              deployments={deployments.value}
              editing={editing}
            />
          )}
        </Panel>
      ) : null}
    </>
  );
}

export default function AliasesPage({
  searchParams,
}: PageProps<"/console/aliases">) {
  return (
    <>
      <PageHeader title="Model aliases" />
      <Suspense fallback={<TableSkeleton rows={4} />}>
        <Aliases searchParams={searchParams} />
      </Suspense>
    </>
  );
}
