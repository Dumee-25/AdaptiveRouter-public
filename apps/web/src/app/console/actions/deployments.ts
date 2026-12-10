"use server";

/**
 * Deployments: registering a model on a provider account, and changing it.
 *
 * What a form sends is parsed and checked for shape in `lib/deployment-form`;
 * the control API checks everything else and its messages are shown as they are.
 * The organization always comes from the session, never from the form.
 */
import { refresh } from "next/cache";
import { redirect } from "next/navigation";

import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import type { DeploymentOut } from "@/lib/control-api.types";
import { call, requireConsoleContext } from "@/lib/dal";
import {
  createBody,
  readDeploymentForm,
  updateBody,
} from "@/lib/deployment-form";
import { PERMISSIONS } from "@/lib/permissions";

const NOT_PERMITTED: ActionState = {
  status: "error",
  message: "Your role does not permit managing deployments.",
};

function shapeErrors(errors: string[]): ActionState {
  return { status: "error", message: errors.join(" ") };
}

export async function createDeployment(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.deploymentsManage)) return NOT_PERMITTED;

  const parsed = readDeploymentForm(formData);
  if (!parsed.ok) return shapeErrors(parsed.errors);

  let created: DeploymentOut;
  try {
    created = await call<DeploymentOut>(
      context.session,
      "/api/v1/deployments",
      {
        method: "POST",
        body: createBody(context.membership.organization_id, parsed.fields),
      },
    );
  } catch (error) {
    return failure(error);
  }
  redirect(`/console/deployments/${created.id}`);
}

export async function updateDeployment(
  deploymentId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.deploymentsManage)) return NOT_PERMITTED;

  const parsed = readDeploymentForm(formData);
  if (!parsed.ok) return shapeErrors(parsed.errors);

  try {
    const current = await call<DeploymentOut>(
      context.session,
      `/api/v1/deployments/${deploymentId}`,
    );
    const body = updateBody(current, parsed.fields);
    if (Object.keys(body).length === 0) return done("Nothing changed.");

    const saved = await call<DeploymentOut>(
      context.session,
      `/api/v1/deployments/${deploymentId}`,
      { method: "PATCH", body },
    );
    refresh();
    return done(
      saved.capability_version !== current.capability_version
        ? `Saved. The model, capabilities or limits changed, so this is now capability version ${saved.capability_version}: quality results recorded for the earlier version no longer count.`
        : "Saved.",
    );
  } catch (error) {
    return failure(error);
  }
}

export async function setDeploymentEnabled(
  deploymentId: string,
  enabled: boolean,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.deploymentsManage)) return NOT_PERMITTED;
  try {
    await call<DeploymentOut>(
      context.session,
      `/api/v1/deployments/${deploymentId}`,
      { method: "PATCH", body: { enabled } },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    enabled
      ? "Enabled. Requests can be routed to it again."
      : "Disabled. Nothing is routed to it until you enable it again.",
  );
}

/** Refused by the API while an alias still uses the deployment; its message is shown as it is. */
export async function deleteDeployment(
  deploymentId: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.deploymentsManage)) return NOT_PERMITTED;
  try {
    await call<void>(context.session, `/api/v1/deployments/${deploymentId}`, {
      method: "DELETE",
    });
  } catch (error) {
    return failure(error);
  }
  redirect("/console/deployments");
}
