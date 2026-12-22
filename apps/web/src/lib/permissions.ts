/**
 * What the signed-in person's role allows, as the control API reports it.
 *
 * The list comes from `GET /api/v1/me` (`memberships[].permissions`), so this
 * file holds no copy of the role matrix to drift. It decides what the interface
 * offers; the API decides what is allowed, on every request.
 */
export const PERMISSIONS = {
  orgManage: "org.manage",
  membersRead: "members.read",
  membersManage: "members.manage",
  projectsRead: "projects.read",
  projectsCreate: "projects.create",
  providersRead: "providers.read",
  providersManage: "providers.manage",
  deploymentsRead: "deployments.read",
  deploymentsManage: "deployments.manage",
  aliasesManage: "aliases.manage",
  keysRead: "keys.read",
  keysCreate: "keys.create",
  keysRevoke: "keys.revoke",
  policiesRead: "policies.read",
  policiesValidate: "policies.validate",
  policiesPublish: "policies.publish",
  auditRead: "audit.read",
  budgetsRead: "budgets.read",
  budgetsManage: "budgets.manage",
  limitsManage: "limits.manage",
  insightsRead: "insights.read",
  spendRead: "spend.read",
  tracesRead: "traces.read",
  labRead: "lab.read",
  labRun: "lab.run",
  labRunLive: "lab.run_live",
  evaluationsManage: "evaluations.manage",
  shadowRunLive: "shadow.run_live",
} as const;

export type Permission = (typeof PERMISSIONS)[keyof typeof PERMISSIONS];

export function can(
  granted: readonly string[],
  permission: Permission,
): boolean {
  return granted.includes(permission);
}

const ROLE_LABELS: Record<string, string> = {
  owner: "Owner",
  admin: "Administrator",
  engineer: "Engineer",
  analyst: "Analyst",
  viewer: "Viewer",
};

export function roleLabel(role: string): string {
  return ROLE_LABELS[role] ?? role;
}
