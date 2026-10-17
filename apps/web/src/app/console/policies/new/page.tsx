import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { submitPolicyDocument } from "@/app/console/actions/policies";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import {
  Denied,
  Field,
  Notice,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type {
  AliasList,
  PolicyList,
  VersionDetail,
} from "@/lib/control-api.types";
import { attempt, call, requireProjectContext } from "@/lib/dal";
import { freshPolicyName, policyTemplate } from "@/lib/policy-template";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Write a policy" };

async function Editor({
  searchParams,
}: {
  searchParams: PageProps<"/console/policies/new">["searchParams"];
}) {
  const query = await searchParams;
  const context = await requireProjectContext();
  const canValidate = context.can(PERMISSIONS.policiesValidate);
  const canPublish = context.can(PERMISSIONS.policiesPublish);
  if (!canValidate && !canPublish)
    return <Denied what="write routing policies" />;

  const base = `/api/v1/projects/${context.project.id}`;
  const fromName = typeof query.from === "string" ? query.from : null;
  const fromVersion =
    typeof query.version === "string"
      ? Number.parseInt(query.version, 10)
      : NaN;

  const [aliases, policies, source] = await Promise.all([
    attempt(() => call<AliasList>(context.session, `${base}/aliases`)),
    attempt(() => call<PolicyList>(context.session, `${base}/policies`)),
    // Start from an existing version when asked: editing a policy is publishing a new version of it.
    fromName !== null && Number.isInteger(fromVersion)
      ? attempt(() =>
          call<VersionDetail>(
            context.session,
            `${base}/policies/${encodeURIComponent(fromName)}/versions/${fromVersion}`,
          ),
        )
      : null,
  ]);
  if (!aliases.ok) return <Problem error={aliases.error} />;

  const aliasNames = aliases.value.data
    .filter((a) => a.status === "active")
    .map((a) => a.alias);
  const taken = policies.ok ? policies.value.data.map((p) => p.name) : [];
  const start =
    source?.ok === true
      ? source.value.document
      : policyTemplate(freshPolicyName(taken), aliasNames);
  const text = JSON.stringify(start, null, 2);

  return (
    <>
      {aliasNames.length === 0 ? (
        <Notice tone="warn" title="This project has no active aliases">
          A policy can only route among the project&apos;s model aliases.{" "}
          <Link href="/console/aliases">Create one first</Link>; until then no
          policy will validate.
        </Notice>
      ) : null}
      {source !== null && !source.ok ? <Problem error={source.error} /> : null}
      <Panel
        title="Policy document"
        description={
          source?.ok
            ? `Starting from version ${fromVersion} of “${fromName}”. Publishing adds a new version; the policy's name is in the document.`
            : "Starting from a template built from this project's aliases. Change the name to publish a new policy, or keep an existing name to add a version of it."
        }
      >
        <ActionForm
          action={submitPolicyDocument}
          className="form-stack"
          resetOnSuccess={false}
        >
          <Field
            label="Document (JSON)"
            htmlFor="document"
            hint="Check it as often as you like: nothing is stored until you publish. Publishing adds an immutable version and changes nothing that serves; you activate it afterwards."
          >
            <textarea
              id="document"
              name="document"
              rows={26}
              defaultValue={text}
              spellCheck={false}
              autoCapitalize="off"
              autoCorrect="off"
              maxLength={200000}
            />
          </Field>
          <div className="btn-row">
            {canValidate ? (
              <SubmitButton
                intent="validate"
                variant="secondary"
                pendingLabel="Checking…"
              >
                Check
              </SubmitButton>
            ) : null}
            {canPublish ? (
              <SubmitButton intent="publish" pendingLabel="Publishing…">
                Publish as the next version
              </SubmitButton>
            ) : null}
            <Link href="/console/policies" className="btn btn-quiet">
              Cancel
            </Link>
          </div>
        </ActionForm>
      </Panel>
    </>
  );
}

export default function NewPolicyPage({
  searchParams,
}: PageProps<"/console/policies/new">) {
  return (
    <>
      <PageHeader
        title="Write a policy"
        description="A policy is a document: the routing strategy, the hard limits it must respect, and the rules for failure. It is checked against this project's aliases, providers and regions."
      />
      <Suspense fallback={<TableSkeleton rows={6} />}>
        <Editor searchParams={searchParams} />
      </Suspense>
    </>
  );
}
