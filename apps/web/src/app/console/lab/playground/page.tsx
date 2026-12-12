import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { PlaygroundForm } from "@/components/client/playground-form";
import {
  Denied,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { AliasList, PolicyList } from "@/lib/control-api.types";
import { attempt, call, requireProjectContext } from "@/lib/dal";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Lab playground" };

async function Playground() {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.labRun))
    return <Denied what="use the Lab playground" />;
  const projectPath = `/api/v1/projects/${context.project.id}`;
  const [policies, aliases] = await Promise.all([
    attempt(() => call<PolicyList>(context.session, `${projectPath}/policies`)),
    attempt(() => call<AliasList>(context.session, `${projectPath}/aliases`)),
  ]);
  if (!policies.ok) return <Problem error={policies.error} />;
  if (!aliases.ok) return <Problem error={aliases.error} />;
  return (
    <Panel
      title={`Try a prompt in ${context.project.name}`}
      description="The router decides among the deployments the operator allows Lab to call, under the policy you choose; the gateway makes the call and meters it like any other (origin “lab”, charged to this project's budgets). The answer is shown here once and stored nowhere."
    >
      <PlaygroundForm
        taskClasses={context.project.task_classes}
        policies={policies.value.data
          .filter((policy) => policy.active_version !== null)
          .map((policy) => policy.name)}
        aliases={aliases.value.data.map((alias) => alias.alias)}
        canTrace={context.can(PERMISSIONS.tracesRead)}
      />
    </Panel>
  );
}

export default function PlaygroundPage() {
  return (
    <>
      <PageHeader
        title="Lab: playground"
        description={
          <>
            One live call at a time, to see what a policy chooses and what it
            costs. To compare policies on many samples, start a{" "}
            <Link href="/console/lab">benchmark</Link>.
          </>
        }
      />
      <Suspense fallback={<TableSkeleton rows={4} />}>
        <Playground />
      </Suspense>
    </>
  );
}
