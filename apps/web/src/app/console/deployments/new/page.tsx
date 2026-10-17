import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { createDeployment } from "@/app/console/actions/deployments";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { DeploymentFields } from "@/components/deployment-fields";
import {
  Denied,
  EmptyState,
  PageHeader,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { ProviderOut } from "@/lib/control-api.types";
import { attempt, fetchAll, requireConsoleContext } from "@/lib/dal";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Add a deployment" };

async function NewDeployment() {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.deploymentsManage)) {
    return <Denied what="add deployments" />;
  }
  const result = await attempt(() =>
    fetchAll<ProviderOut>(context.session, "/api/v1/providers", {
      organization_id: context.membership.organization_id,
    }),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const providers = result.value.filter((p) => p.status !== "disabled");

  if (providers.length === 0) {
    return (
      <EmptyState
        title="Connect a provider first"
        action={
          <Link href="/console/providers/new" className="btn btn-primary">
            Add a provider
          </Link>
        }
      >
        A deployment is a model on a provider account, so there has to be an
        account to put it on.
      </EmptyState>
    );
  }

  return (
    <ActionForm
      action={createDeployment}
      className="form-stack"
      resetOnSuccess={false}
    >
      <DeploymentFields providers={providers} />
      <div className="btn-row">
        <SubmitButton pendingLabel="Saving…">Add deployment</SubmitButton>
        <Link href="/console/deployments" className="btn btn-quiet">
          Cancel
        </Link>
      </div>
    </ActionForm>
  );
}

export default function NewDeploymentPage() {
  return (
    <>
      <PageHeader
        title="Add a deployment"
        description="Describe one model on one of your provider accounts. You can change everything but the account and the name later."
      />
      <Suspense fallback={<TableSkeleton rows={5} />}>
        <NewDeployment />
      </Suspense>
    </>
  );
}
