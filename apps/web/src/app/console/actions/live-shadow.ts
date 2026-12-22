"use server";

/**
 * Live shadow: approve, or end, extra billed calls to what the shadow policy
 * chooses. The two confirmations are the person's own ticks; nothing here fills
 * them in.
 */
import { refresh } from "next/cache";

import { readLiveShadow } from "@/lib/adaptive";
import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import type { LiveShadowState } from "@/lib/control-api.types";
import { call, requireProjectContext } from "@/lib/dal";
import { PERMISSIONS } from "@/lib/permissions";

const NOT_PERMITTED: ActionState = {
  status: "error",
  message: "Your role does not permit approving live shadow calls.",
};

export async function approveLiveShadow(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.shadowRunLive)) return NOT_PERMITTED;
  const read = readLiveShadow(formData);
  if (!read.ok)
    return {
      status: "error",
      message: "Some fields need attention.",
      details: read.errors,
    };
  try {
    await call<LiveShadowState>(
      context.session,
      `/api/v1/projects/${context.project.id}/live-shadow`,
      { method: "PUT", body: read.value },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done("Approved. It applies from the next request.");
}

export async function endLiveShadow(
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.shadowRunLive)) return NOT_PERMITTED;
  try {
    await call<LiveShadowState>(
      context.session,
      `/api/v1/projects/${context.project.id}/live-shadow`,
      { method: "DELETE" },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done("Ended. The shadow policy is only observed again.");
}
