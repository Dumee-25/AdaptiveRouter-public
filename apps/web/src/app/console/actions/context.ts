"use server";

/**
 * Who and where: signing out, choosing an organization or project to work in,
 * and creating the first of each.
 */
import { cookies } from "next/headers";
import { redirect } from "next/navigation";
import { refresh } from "next/cache";

import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import { ApiError, SESSION_COOKIE } from "@/lib/api-client";
import { cookiesSecure, PREFERENCE_MAX_AGE_SECONDS } from "@/lib/config";
import type { OrganizationOut, ProjectOut } from "@/lib/control-api.types";
import {
  call,
  ORG_COOKIE,
  PROJECT_COOKIE,
  requireConsoleContext,
  requireSession,
} from "@/lib/dal";
import { text } from "@/lib/form";
import { PERMISSIONS } from "@/lib/permissions";

function preference() {
  return {
    httpOnly: true,
    secure: cookiesSecure(),
    sameSite: "lax" as const,
    path: "/",
    maxAge: PREFERENCE_MAX_AGE_SECONDS,
  };
}

export async function signOut(): Promise<void> {
  const session = await requireSession();
  try {
    await call<void>(session, "/api/v1/auth/logout", { method: "POST" });
  } catch (error) {
    // The cookie is removed either way; an already-dead session is not a problem.
    if (!(error instanceof ApiError)) throw error;
  }
  const jar = await cookies();
  jar.delete(SESSION_COOKIE);
  jar.delete(ORG_COOKIE);
  jar.delete(PROJECT_COOKIE);
  redirect("/login");
}

export async function selectOrganization(formData: FormData): Promise<void> {
  const session = await requireSession();
  const wanted = text(formData, "organization");
  // Only an organization the person belongs to can be remembered.
  if (session.me.memberships.some((m) => m.organization_id === wanted)) {
    const jar = await cookies();
    jar.set(ORG_COOKIE, wanted, preference());
    jar.delete(PROJECT_COOKIE);
  }
  redirect("/console");
}

export async function selectProject(formData: FormData): Promise<void> {
  const context = await requireConsoleContext();
  const wanted = text(formData, "project");
  if (context.projects.some((p) => p.id === wanted)) {
    (await cookies()).set(PROJECT_COOKIE, wanted, preference());
  }
  refresh();
}

export async function createOrganization(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const session = await requireSession();
  let created: OrganizationOut;
  try {
    created = await call<OrganizationOut>(session, "/api/v1/organizations", {
      method: "POST",
      body: { name: text(formData, "name") },
    });
  } catch (error) {
    return failure(error);
  }
  const jar = await cookies();
  jar.set(ORG_COOKIE, created.id, preference());
  jar.delete(PROJECT_COOKIE);
  redirect("/console");
}

export async function createProject(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.projectsCreate)) {
    return {
      status: "error",
      message: "Your role does not permit creating projects.",
    };
  }
  let created: ProjectOut;
  try {
    created = await call<ProjectOut>(context.session, "/api/v1/projects", {
      method: "POST",
      body: {
        organization_id: context.membership.organization_id,
        name: text(formData, "name"),
        environment: text(formData, "environment") || "development",
      },
    });
  } catch (error) {
    return failure(error);
  }
  (await cookies()).set(PROJECT_COOKIE, created.id, preference());
  refresh();
  return done(`Created the project “${created.name}” and switched to it.`);
}
