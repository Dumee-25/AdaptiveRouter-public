import type { Metadata } from "next";
import { Suspense } from "react";

import { createProject } from "@/app/console/actions/context";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import {
  Denied,
  EmptyState,
  Field,
  Mono,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { ProjectList } from "@/lib/control-api.types";
import { attempt, call, requireConsoleContext } from "@/lib/dal";
import { formatTimestamp } from "@/lib/format";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Projects" };

async function Projects() {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.projectsRead))
    return <Denied what="see this organization's projects" />;

  const result = await attempt(() =>
    call<ProjectList>(context.session, "/api/v1/projects", {
      query: {
        organization_id: context.membership.organization_id,
        limit: 100,
      },
    }),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const projects = result.value.data;

  return (
    <>
      <Panel
        title={`Projects in ${context.membership.organization_name}`}
        description="A project is where an application's keys, model aliases and routing policies live. Keys and policies never cross projects."
      >
        {projects.length === 0 ? (
          <EmptyState title="No projects yet">
            Create one below. Its model aliases, API keys and routing policies
            are managed separately from every other project&apos;s.
          </EmptyState>
        ) : (
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">Projects</caption>
              <thead>
                <tr>
                  <th scope="col">Name</th>
                  <th scope="col">Environment</th>
                  <th scope="col">Task classes</th>
                  <th scope="col">Created</th>
                </tr>
              </thead>
              <tbody>
                {projects.map((project) => (
                  <tr key={project.id}>
                    <th scope="row">
                      {project.name}
                      {project.id === context.project?.id ? (
                        <span className="tag">current</span>
                      ) : null}
                    </th>
                    <td>{project.environment}</td>
                    <td>
                      {project.task_classes.map((taskClass) => (
                        <Mono key={taskClass}>{taskClass}</Mono>
                      ))}
                    </td>
                    <td>{formatTimestamp(project.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {context.can(PERMISSIONS.projectsCreate) ? (
        <Panel
          title="Create a project"
          description="Keys issued in a production project start with tx_live_, others with tx_test_, so a key shows which kind of traffic it is meant for."
        >
          <ActionForm action={createProject} className="form form-inline">
            <Field label="Name" htmlFor="project-name">
              <input id="project-name" name="name" required maxLength={200} />
            </Field>
            <Field label="Environment" htmlFor="project-environment">
              <select
                id="project-environment"
                name="environment"
                defaultValue="development"
              >
                <option value="development">development</option>
                <option value="staging">staging</option>
                <option value="production">production</option>
              </select>
            </Field>
            <div className="btn-row">
              <SubmitButton pendingLabel="Creating…">
                Create project
              </SubmitButton>
            </div>
          </ActionForm>
        </Panel>
      ) : null}
    </>
  );
}

export default function ProjectsPage() {
  return (
    <>
      <PageHeader title="Projects" />
      <Suspense fallback={<TableSkeleton />}>
        <Projects />
      </Suspense>
    </>
  );
}
