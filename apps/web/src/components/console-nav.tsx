import Link from "next/link";

import { signOut } from "@/app/console/actions/context";
import { NavLink } from "@/components/client/nav-link";
import { getConsoleContext } from "@/lib/dal";
import { PERMISSIONS, roleLabel, type Permission } from "@/lib/permissions";

interface NavItem {
  href: string;
  label: string;
  /** Offered only to roles that include this permission. */
  needs: Permission;
  /** Only meaningful with a project selected. */
  project?: boolean;
  /** Pages under this one have their own entries. */
  exact?: boolean;
}

const GROUPS: ReadonlyArray<{ title: string; items: readonly NavItem[] }> = [
  {
    title: "Connect",
    items: [
      {
        href: "/console/providers",
        label: "Providers",
        needs: PERMISSIONS.providersRead,
      },
      {
        href: "/console/deployments",
        label: "Deployments",
        needs: PERMISSIONS.deploymentsRead,
      },
      {
        href: "/console/aliases",
        label: "Model aliases",
        needs: PERMISSIONS.deploymentsRead,
        project: true,
      },
      {
        href: "/console/keys",
        label: "API keys",
        needs: PERMISSIONS.keysRead,
        project: true,
      },
    ],
  },
  {
    title: "Routing",
    items: [
      {
        href: "/console/policies",
        label: "Policies",
        needs: PERMISSIONS.policiesRead,
        project: true,
      },
    ],
  },
  {
    title: "Insights",
    items: [
      {
        href: "/console/insights",
        label: "Traffic and latency",
        needs: PERMISSIONS.insightsRead,
        exact: true,
      },
      {
        href: "/console/insights/requests",
        label: "Decision Explorer",
        needs: PERMISSIONS.tracesRead,
      },
      {
        href: "/console/insights/observe",
        label: "Observe mode",
        needs: PERMISSIONS.insightsRead,
        project: true,
      },
      {
        href: "/console/insights/calibration",
        label: "Calibration",
        needs: PERMISSIONS.insightsRead,
        project: true,
      },
    ],
  },
  {
    title: "Spend",
    items: [
      {
        href: "/console/insights/usage",
        label: "Usage and cost",
        needs: PERMISSIONS.spendRead,
      },
      {
        href: "/console/budgets",
        label: "Budgets",
        needs: PERMISSIONS.budgetsRead,
        project: true,
      },
    ],
  },
  {
    title: "Lab",
    items: [
      {
        href: "/console/lab",
        label: "Benchmarks",
        needs: PERMISSIONS.labRead,
        project: true,
        exact: true,
      },
      {
        href: "/console/lab/evaluations",
        label: "Evaluation sets",
        needs: PERMISSIONS.labRead,
        project: true,
      },
      {
        href: "/console/lab/playground",
        label: "Playground",
        needs: PERMISSIONS.labRun,
        project: true,
      },
    ],
  },
  {
    title: "Admin",
    items: [
      {
        href: "/console/projects",
        label: "Projects",
        needs: PERMISSIONS.projectsRead,
      },
      { href: "/console/team", label: "Team", needs: PERMISSIONS.membersRead },
      {
        href: "/console/audit",
        label: "Audit log",
        needs: PERMISSIONS.auditRead,
      },
    ],
  },
];

/** The sidebar. What it offers follows the person's role: it never lists what would be refused. */
export async function ConsoleNav() {
  const context = await getConsoleContext();
  const groups = GROUPS.map((group) => ({
    title: group.title,
    items: group.items.filter(
      (item) =>
        context !== null &&
        context.can(item.needs) &&
        (!item.project || context.project !== null),
    ),
  })).filter((group) => group.items.length > 0);

  return (
    <nav aria-label="Console" className="nav">
      <NavLink href="/console" exact>
        Overview
      </NavLink>
      {groups.map((group) => (
        <div key={group.title} className="nav-group">
          <p className="nav-heading">{group.title}</p>
          {group.items.map((item) => (
            <NavLink key={item.href} href={item.href} exact={item.exact}>
              {item.label}
            </NavLink>
          ))}
        </div>
      ))}
      <div className="nav-foot">
        {context ? (
          <p className="nav-user">
            <span className="nav-user-email">
              {context.session.me.user.email}
            </span>
            <span className="muted">{roleLabel(context.membership.role)}</span>
          </p>
        ) : null}
        <form action={signOut}>
          <button type="submit" className="btn btn-quiet btn-block">
            Sign out
          </button>
        </form>
        <p className="nav-links">
          <Link href="/console/account">Your account</Link>
          {" · "}
          <Link href="/">Service status</Link>
        </p>
      </div>
    </nav>
  );
}
