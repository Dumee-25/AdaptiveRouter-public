import { ContextSwitcher } from "@/components/client/context-switcher";
import { getConsoleContext } from "@/lib/dal";
import { roleLabel } from "@/lib/permissions";

/** The strip above every console page: where you are working, and as what. */
export async function ContextBar() {
  const context = await getConsoleContext();
  if (!context) return <div className="context-bar" />;

  return (
    <div className="context-bar">
      <ContextSwitcher
        organizations={context.memberships.map((m) => ({
          id: m.organization_id,
          label: `${m.organization_name} (${roleLabel(m.role)})`,
        }))}
        organizationId={context.membership.organization_id}
        projects={context.projects.map((p) => ({
          id: p.id,
          label: `${p.name} · ${p.environment}`,
        }))}
        projectId={context.project?.id ?? null}
      />
    </div>
  );
}
