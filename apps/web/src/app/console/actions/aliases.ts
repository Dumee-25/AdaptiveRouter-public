"use server";

/** Model aliases: the names a project's clients and policies use for its deployments. */
import { refresh } from "next/cache";

import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import { readAliasForm } from "@/lib/alias-form";
import type { AliasOut } from "@/lib/control-api.types";
import { call, requireProjectContext } from "@/lib/dal";
import { PERMISSIONS } from "@/lib/permissions";

const NOT_PERMITTED: ActionState = {
  status: "error",
  message: "Your role does not permit changing model aliases.",
};

export async function saveAlias(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.aliasesManage)) return NOT_PERMITTED;

  const parsed = readAliasForm(formData);
  if (!parsed.ok) return { status: "error", message: parsed.errors.join(" ") };

  try {
    await call<AliasOut>(
      context.session,
      `/api/v1/projects/${context.project.id}/aliases/${encodeURIComponent(parsed.alias)}`,
      { method: "PUT", body: parsed.body },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    `Saved the alias “${parsed.alias}”. The gateway uses it within a few seconds.`,
  );
}

export async function deleteAlias(
  alias: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.aliasesManage)) return NOT_PERMITTED;
  try {
    await call<void>(
      context.session,
      `/api/v1/projects/${context.project.id}/aliases/${encodeURIComponent(alias)}`,
      { method: "DELETE" },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(`Removed the alias “${alias}”.`);
}
