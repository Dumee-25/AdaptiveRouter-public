import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { clearShadowPolicy } from "@/app/console/actions/policies";
import { ConfirmAction } from "@/components/client/confirm-action";
import {
  Denied,
  EmptyState,
  Notice,
  PageHeader,
  Panel,
  Problem,
  Tag,
  TableSkeleton,
} from "@/components/ui";
import type { PolicyList } from "@/lib/control-api.types";
import { attempt, call, requireProjectContext } from "@/lib/dal";
import { plural } from "@/lib/format";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Policies" };

async function Policies() {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.policiesRead)) {
    return <Denied what="see this project's routing policies" />;
  }
  const canPublish = context.can(PERMISSIONS.policiesPublish);
  const result = await attempt(() =>
    call<PolicyList>(
      context.session,
      `/api/v1/projects/${context.project.id}/policies`,
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const {
    data: policies,
    default_policy: defaultPolicy,
    shadow,
  } = result.value;

  return (
    <>
      <Panel
        title="In force for this project"
        description="What the gateway applies to a request that does not name a policy."
      >
        {defaultPolicy ? (
          <p>
            Default policy:{" "}
            <Link
              href={`/console/policies/${encodeURIComponent(defaultPolicy)}`}
            >
              {defaultPolicy}
            </Link>
            .
          </p>
        ) : (
          <Notice tone="warn" title="No default policy">
            Requests that use <code className="mono">tenax/auto</code> or an
            alias without naming a policy are refused until one is set. A
            project is never served ungoverned.
          </Notice>
        )}
        {shadow ? (
          <div className="inline-note">
            <p>
              Observe mode is evaluating{" "}
              <Link
                href={`/console/policies/${encodeURIComponent(shadow.policy)}`}
              >
                {shadow.policy}
              </Link>{" "}
              version {shadow.version} beside what is served, recording what it
              would have chosen. It changes no response and makes no upstream
              call.
            </p>
            {canPublish ? (
              <ConfirmAction
                label="Turn observe mode off"
                confirmLabel="Turn off"
                variant="primary"
                prompt="Stop evaluating the observed version?"
                action={clearShadowPolicy}
              />
            ) : null}
          </div>
        ) : null}
      </Panel>

      {policies.length === 0 ? (
        <EmptyState
          title="No policies yet"
          action={
            canPublish ? (
              <Link href="/console/policies/new" className="btn btn-primary">
                Write a policy
              </Link>
            ) : null
          }
        >
          A policy says how requests are routed among this project&apos;s model
          aliases: the strategy, the hard limits (cost, deadline, providers,
          region) and what to do about quality.
        </EmptyState>
      ) : (
        <div className="table-wrap">
          <table className="data">
            <caption className="sr-only">Routing policies</caption>
            <thead>
              <tr>
                <th scope="col">Policy</th>
                <th scope="col">In force</th>
                <th scope="col">Versions</th>
                <th scope="col">Roles</th>
              </tr>
            </thead>
            <tbody>
              {policies.map((policy) => (
                <tr key={policy.name}>
                  <th scope="row">
                    <Link
                      href={`/console/policies/${encodeURIComponent(policy.name)}`}
                    >
                      {policy.name}
                    </Link>
                  </th>
                  <td>
                    {policy.active_version === null ? (
                      <span className="muted">no version active</span>
                    ) : (
                      `version ${policy.active_version}`
                    )}
                  </td>
                  <td>{plural(policy.latest_version, "version")}</td>
                  <td>
                    {policy.default ? <Tag>default</Tag> : null}
                    {shadow?.policy === policy.name ? (
                      <Tag>observed: v{shadow.version}</Tag>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}

async function WriteButton() {
  const context = await requireProjectContext();
  if (
    !context.can(PERMISSIONS.policiesPublish) &&
    !context.can(PERMISSIONS.policiesValidate)
  ) {
    return null;
  }
  return (
    <Link href="/console/policies/new" className="btn btn-primary">
      Write a policy
    </Link>
  );
}

export default function PoliciesPage() {
  return (
    <>
      <PageHeader
        title="Routing policies"
        description="How this project's requests are routed. A published version never changes; what serves is a pointer you move, so a change can be rolled back in one step."
        actions={
          <Suspense fallback={null}>
            <WriteButton />
          </Suspense>
        }
      />
      <Suspense fallback={<TableSkeleton rows={4} />}>
        <Policies />
      </Suspense>
    </>
  );
}
