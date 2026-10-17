import type { Metadata } from "next";
import { Suspense } from "react";

import {
  addMember,
  changeRole,
  removeMember,
} from "@/app/console/actions/team";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { ConfirmAction } from "@/components/client/confirm-action";
import {
  Denied,
  Field,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { MemberOut, Role } from "@/lib/control-api.types";
import { attempt, fetchAll, requireConsoleContext } from "@/lib/dal";
import { formatTimestamp } from "@/lib/format";
import { PERMISSIONS, roleLabel } from "@/lib/permissions";

export const metadata: Metadata = { title: "Team" };

const ALL_ROLES: readonly Role[] = [
  "owner",
  "admin",
  "engineer",
  "analyst",
  "viewer",
];
/** What an administrator (who is not an owner) can hand out. The API enforces it. */
const ADMIN_ASSIGNABLE: readonly Role[] = ["engineer", "analyst", "viewer"];

const ROLE_HELP: ReadonlyArray<readonly [Role, string]> = [
  ["owner", "Everything, including the organization itself and other owners."],
  [
    "admin",
    "Everything except the organization itself; manages engineers, analysts and viewers.",
  ],
  [
    "engineer",
    "Reads everything, creates API keys and tries policies. Cannot change providers, publish policies or revoke keys.",
  ],
  ["analyst", "Reads projects, deployments and policies."],
  ["viewer", "Reads projects and deployments."],
];

async function Team() {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.membersRead))
    return <Denied what="see this organization's members" />;
  const manage = context.can(PERMISSIONS.membersManage);
  const assignable =
    context.membership.role === "owner" ? ALL_ROLES : ADMIN_ASSIGNABLE;

  const result = await attempt(() =>
    fetchAll<MemberOut>(
      context.session,
      `/api/v1/organizations/${context.membership.organization_id}/members`,
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const me = context.session.me.user.id;

  return (
    <>
      <Panel
        title={`Members of ${context.membership.organization_name}`}
        description="Roles are per organization. A role decides what a person can do here and in every project of the organization."
      >
        <div className="table-wrap">
          <table className="data">
            <caption className="sr-only">Members</caption>
            <thead>
              <tr>
                <th scope="col">Person</th>
                <th scope="col">Role</th>
                <th scope="col">Joined</th>
                {manage ? <th scope="col">Actions</th> : null}
              </tr>
            </thead>
            <tbody>
              {result.value.map((member) => (
                <tr key={member.user_id}>
                  <th scope="row">
                    {member.display_name ?? member.email}
                    <span className="row-sub">
                      {member.display_name ? member.email : null}
                      {member.user_id === me ? " (you)" : null}
                    </span>
                  </th>
                  <td>
                    {manage && member.user_id !== me ? (
                      <ActionForm
                        action={changeRole.bind(null, member.user_id)}
                        className="form-inline-compact"
                        resetOnSuccess={false}
                      >
                        <select
                          name="role"
                          defaultValue={member.role}
                          aria-label={`Role of ${member.email}`}
                        >
                          {ALL_ROLES.filter(
                            (role) =>
                              assignable.includes(role) || role === member.role,
                          ).map((role) => (
                            <option key={role} value={role}>
                              {roleLabel(role)}
                            </option>
                          ))}
                        </select>
                        <SubmitButton
                          variant="secondary"
                          pendingLabel="Saving…"
                        >
                          Save
                        </SubmitButton>
                      </ActionForm>
                    ) : (
                      roleLabel(member.role)
                    )}
                  </td>
                  <td>{formatTimestamp(member.joined_at)}</td>
                  {manage ? (
                    <td>
                      {member.user_id === me ? (
                        <span className="muted">—</span>
                      ) : (
                        <ConfirmAction
                          label="Remove…"
                          confirmLabel="Remove"
                          prompt={`Remove ${member.email} from the organization? They lose access at once.`}
                          action={removeMember.bind(null, member.user_id)}
                        />
                      )}
                    </td>
                  ) : null}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>

      {manage ? (
        <Panel
          title="Add someone"
          description="They need an account first: ask them to sign up, then add their e-mail address here."
        >
          <ActionForm action={addMember} className="form form-inline">
            <Field label="E-mail" htmlFor="member-email">
              <input
                id="member-email"
                name="email"
                type="email"
                required
                maxLength={320}
                autoComplete="off"
              />
            </Field>
            <Field label="Role" htmlFor="member-role">
              <select id="member-role" name="role" defaultValue="viewer">
                {assignable.map((role) => (
                  <option key={role} value={role}>
                    {roleLabel(role)}
                  </option>
                ))}
              </select>
            </Field>
            <div className="btn-row">
              <SubmitButton pendingLabel="Adding…">Add</SubmitButton>
            </div>
          </ActionForm>
        </Panel>
      ) : null}

      <Panel title="What the roles mean">
        <dl className="facts">
          {ROLE_HELP.map(([role, help]) => (
            <div key={role}>
              <dt>{roleLabel(role)}</dt>
              <dd>{help}</dd>
            </div>
          ))}
        </dl>
      </Panel>
    </>
  );
}

export default function TeamPage() {
  return (
    <>
      <PageHeader title="Team" />
      <Suspense fallback={<TableSkeleton rows={4} />}>
        <Team />
      </Suspense>
    </>
  );
}
