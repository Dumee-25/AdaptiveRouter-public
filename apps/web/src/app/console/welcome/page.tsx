import type { Metadata } from "next";
import { redirect } from "next/navigation";
import { Suspense } from "react";

import { createOrganization } from "@/app/console/actions/context";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { Field, PageHeader, Panel, TableSkeleton } from "@/components/ui";
import { requireSession } from "@/lib/dal";

export const metadata: Metadata = { title: "Welcome" };

async function CreateOrganization() {
  const session = await requireSession();
  if (session.me.memberships.length > 0) redirect("/console");

  return (
    <Panel title="Create your organization">
      <ActionForm action={createOrganization} className="form">
        <Field
          label="Organization name"
          htmlFor="name"
          hint="A company, a team or a product. People you add later share it, and it owns the providers, credentials and models you connect."
        >
          <input id="name" name="name" required maxLength={200} autoFocus />
        </Field>
        <div className="btn-row">
          <SubmitButton pendingLabel="Creating…">
            Create organization
          </SubmitButton>
        </div>
      </ActionForm>
    </Panel>
  );
}

export default function WelcomePage() {
  return (
    <>
      <PageHeader
        title="Welcome to Tenax"
        description="Tenax sits between your applications and the AI models they use, and routes each request under a policy you control. Start by creating an organization: you will be its owner."
      />
      <Suspense fallback={<TableSkeleton rows={2} />}>
        <CreateOrganization />
      </Suspense>
    </>
  );
}
