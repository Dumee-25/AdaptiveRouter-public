"use server";

/** The organization's members and their roles. The API decides who may grant what. */
import { refresh } from "next/cache";

import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import type { MemberOut } from "@/lib/control-api.types";
import { call, requireConsoleContext } from "@/lib/dal";
import { text } from "@/lib/form";
import { PERMISSIONS } from "@/lib/permissions";

const NOT_PERMITTED: ActionState = {
  status: "error",
  message: "Your role does not permit managing the team.",
};

export async function addMember(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.membersManage)) return NOT_PERMITTED;
  const email = text(formData, "email");
  try {
    await call<MemberOut>(
      context.session,
      `/api/v1/organizations/${context.membership.organization_id}/members`,
      { method: "POST", body: { email, role: text(formData, "role") } },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(`Added ${email}.`);
}

export async function changeRole(
  userId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.membersManage)) return NOT_PERMITTED;
  try {
    await call<MemberOut>(
      context.session,
      `/api/v1/organizations/${context.membership.organization_id}/members/${userId}`,
      { method: "PATCH", body: { role: text(formData, "role") } },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done("Role changed. It applies from the person's next request.");
}

export async function removeMember(
  userId: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.membersManage)) return NOT_PERMITTED;
  try {
    await call<void>(
      context.session,
      `/api/v1/organizations/${context.membership.organization_id}/members/${userId}`,
      { method: "DELETE" },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done("Removed from the organization.");
}
