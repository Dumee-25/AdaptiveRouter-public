"use client";

import {
  selectOrganization,
  selectProject,
} from "@/app/console/actions/context";

interface Choice {
  id: string;
  label: string;
}

/**
 * Which organization and project the console is showing.
 *
 * Choosing is a remembered preference, not a permission: the server checks the
 * choice against what the person belongs to on every request, so a hand-edited
 * cookie gets them nothing. Without script, the Switch buttons do the same.
 */
export function ContextSwitcher({
  organizations,
  organizationId,
  projects,
  projectId,
}: {
  organizations: Choice[];
  organizationId: string;
  projects: Choice[];
  projectId: string | null;
}) {
  return (
    <div className="switchers">
      <form action={selectOrganization} className="switcher">
        <label htmlFor="switch-organization">Organization</label>
        <select
          id="switch-organization"
          name="organization"
          defaultValue={organizationId}
          onChange={(event) => event.currentTarget.form?.requestSubmit()}
        >
          {organizations.map((choice) => (
            <option key={choice.id} value={choice.id}>
              {choice.label}
            </option>
          ))}
        </select>
        <noscript>
          <button type="submit" className="btn btn-quiet">
            Switch
          </button>
        </noscript>
      </form>

      {projects.length > 0 ? (
        <form action={selectProject} className="switcher">
          <label htmlFor="switch-project">Project</label>
          <select
            id="switch-project"
            name="project"
            defaultValue={projectId ?? undefined}
            onChange={(event) => event.currentTarget.form?.requestSubmit()}
          >
            {projects.map((choice) => (
              <option key={choice.id} value={choice.id}>
                {choice.label}
              </option>
            ))}
          </select>
          <noscript>
            <button type="submit" className="btn btn-quiet">
              Switch
            </button>
          </noscript>
        </form>
      ) : (
        <p className="switcher muted">No projects yet</p>
      )}
    </div>
  );
}
