"use server";

/**
 * Policy canaries: start one, change its share, promote it, stop it.
 *
 * The control API decides who may do it, whether the candidate loosens a hard
 * constraint, and whether there is enough evidence to promote; its answer is
 * what the person sees.
 */
import { refresh } from "next/cache";

import { readCanary, readCanaryPercent } from "@/lib/adaptive";
import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import type { CanaryDetail } from "@/lib/control-api.types";
import { call, requireProjectContext } from "@/lib/dal";
import { checked } from "@/lib/form";
import { PERMISSIONS } from "@/lib/permissions";

const NOT_PERMITTED: ActionState = {
  status: "error",
  message: "Your role does not permit changing what a policy serves.",
};

function invalid(errors: string[]): ActionState {
  return {
    status: "error",
    message: "Some fields need attention.",
    details: errors,
  };
}

export async function startCanary(
  policy: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.policiesPublish)) return NOT_PERMITTED;
  const read = readCanary(formData);
  if (!read.ok) return invalid(read.errors);
  try {
    await call<CanaryDetail>(
      context.session,
      `/api/v1/projects/${context.project.id}/policies/${encodeURIComponent(policy)}/canaries`,
      { method: "POST", body: read.value },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    `Started. Version ${read.value.candidate_version} gets its share after the first guardrail check.`,
  );
}

export async function changeCanary(
  canaryId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.policiesPublish)) return NOT_PERMITTED;
  const read = readCanaryPercent(formData);
  if (!read.ok) return invalid(read.errors);
  try {
    await call<CanaryDetail>(
      context.session,
      `/api/v1/projects/${context.project.id}/canaries/${encodeURIComponent(canaryId)}`,
      { method: "PATCH", body: { percent: read.value } },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    `The candidate now gets about ${read.value}%. The comparison starts again from here.`,
  );
}

export async function promoteCanary(
  canaryId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.policiesPublish)) return NOT_PERMITTED;
  try {
    await call<CanaryDetail>(
      context.session,
      `/api/v1/projects/${context.project.id}/canaries/${encodeURIComponent(canaryId)}/promote`,
      {
        method: "POST",
        body: {
          accept_insufficient_evidence: checked(
            formData,
            "accept_insufficient_evidence",
          ),
        },
      },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done("Promoted. The candidate is now the active version.");
}

export async function stopCanary(
  canaryId: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.policiesPublish)) return NOT_PERMITTED;
  try {
    await call<CanaryDetail>(
      context.session,
      `/api/v1/projects/${context.project.id}/canaries/${encodeURIComponent(canaryId)}/stop`,
      { method: "POST" },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done("Stopped. The active version serves every request again.");
}
