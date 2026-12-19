import type { Metadata } from "next";
import { Suspense } from "react";

import { changePassword } from "@/app/console/actions/account";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { Field, PageHeader, Panel, TableSkeleton } from "@/components/ui";
import { requireSession } from "@/lib/dal";

export const metadata: Metadata = { title: "Your account" };

async function Account() {
  const session = await requireSession();
  const { user } = session.me;

  return (
    <>
      <Panel title="Signed in as">
        <p>
          {user.email}
          {user.display_name ? ` (${user.display_name})` : null}
        </p>
      </Panel>
      <Panel title="Change your password">
        <ActionForm action={changePassword} className="form">
          <Field label="Current password" htmlFor="current_password">
            <input
              id="current_password"
              name="current_password"
              type="password"
              autoComplete="current-password"
              required
              maxLength={256}
            />
          </Field>
          <Field
            label="New password"
            htmlFor="new_password"
            hint="At least 12 characters unless your administrator set otherwise. Your other sessions are signed out; this one stays."
          >
            <input
              id="new_password"
              name="new_password"
              type="password"
              autoComplete="new-password"
              required
              minLength={8}
              maxLength={256}
            />
          </Field>
          <Field label="New password again" htmlFor="confirm_password">
            <input
              id="confirm_password"
              name="confirm_password"
              type="password"
              autoComplete="new-password"
              required
              maxLength={256}
            />
          </Field>
          <div className="btn-row">
            <SubmitButton pendingLabel="Changing…">
              Change password
            </SubmitButton>
          </div>
        </ActionForm>
        <p className="muted">
          Forgot it? Tenax sends no e-mail, so ask your operator to reset it.
        </p>
      </Panel>
    </>
  );
}

export default function AccountPage() {
  return (
    <>
      <PageHeader
        title="Your account"
        description="Your sign-in. Roles and organizations are managed by each organization's owners and admins."
      />
      <Suspense fallback={<TableSkeleton rows={3} />}>
        <Account />
      </Suspense>
    </>
  );
}
