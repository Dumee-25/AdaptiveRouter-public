"use server";

/**
 * Routing policies: check a document, publish it as the next version, and move
 * the pointers (which version serves, which policy is the default, which version
 * is watched in observe mode).
 *
 * Publishing adds an immutable version and changes nothing that serves; a
 * separate, deliberate step activates it. Every step here is an audit event in
 * the control API.
 */
import { refresh } from "next/cache";
import { redirect } from "next/navigation";

import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import type {
  IssueOut,
  PolicyList,
  PolicyOut,
  PublishedOut,
  ValidationOut,
} from "@/lib/control-api.types";
import { call, requireProjectContext } from "@/lib/dal";
import { raw, text } from "@/lib/form";
import { describeJsonError } from "@/lib/json-error";
import { PERMISSIONS } from "@/lib/permissions";

/** The longest document the form accepts (the API's own limit is larger). */
const MAX_DOCUMENT_CHARS = 200_000;

function describeIssue(issue: IssueOut): string {
  return `${issue.path}: ${issue.message} (${issue.code})`;
}

function parseDocument(
  source: string,
):
  | { ok: true; document: Record<string, unknown> }
  | { ok: false; message: string } {
  if (source.trim() === "")
    return { ok: false, message: "Paste or write a policy document first." };
  if (source.length > MAX_DOCUMENT_CHARS) {
    return {
      ok: false,
      message: "That document is larger than the editor accepts.",
    };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(source);
  } catch (error) {
    return { ok: false, message: describeJsonError(error) };
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) {
    return { ok: false, message: "A policy document is a JSON object." };
  }
  return { ok: true, document: parsed as Record<string, unknown> };
}

/** The editor's two buttons: `validate` checks, `publish` adds the next version. */
export async function submitPolicyDocument(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  const intent = text(formData, "intent");
  const parsed = parseDocument(raw(formData, "document"));
  if (!parsed.ok) return { status: "error", message: parsed.message };
  const base = `/api/v1/projects/${context.project.id}/policies`;

  if (intent === "validate") {
    if (!context.can(PERMISSIONS.policiesValidate)) {
      return {
        status: "error",
        message: "Your role does not permit checking policies.",
      };
    }
    try {
      const report = await call<ValidationOut>(
        context.session,
        `${base}/validate`,
        {
          method: "POST",
          body: { document: parsed.document },
        },
      );
      if (!report.ok) {
        return {
          status: "error",
          message: "The policy is not valid yet.",
          details: report.errors.map(describeIssue),
        };
      }
      return done(
        report.warnings.length > 0
          ? "The policy is valid, with warnings. Warnings do not stop it being published."
          : "The policy is valid.",
        undefined,
        report.warnings.map(describeIssue),
      );
    } catch (error) {
      return failure(error);
    }
  }

  if (intent === "publish") {
    if (!context.can(PERMISSIONS.policiesPublish)) {
      return {
        status: "error",
        message: "Your role does not permit publishing policies.",
      };
    }
    let published: PublishedOut;
    try {
      published = await call<PublishedOut>(context.session, base, {
        method: "POST",
        body: { document: parsed.document },
      });
    } catch (error) {
      return failure(error);
    }
    const created = published.created ? "1" : "0";
    redirect(
      `/console/policies/${encodeURIComponent(published.name)}?published=${published.version}&new=${created}`,
    );
  }
  return { status: "error", message: "Choose Check or Publish." };
}

const NOT_PERMITTED: ActionState = {
  status: "error",
  message: "Your role does not permit changing what a policy does.",
};

async function movePointer(
  work: (
    project: string,
    session: Awaited<ReturnType<typeof requireProjectContext>>["session"],
  ) => Promise<unknown>,
  success: string,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.policiesPublish)) return NOT_PERMITTED;
  try {
    await work(context.project.id, context.session);
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(success);
}

export async function activateVersion(
  name: string,
  version: number,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  return movePointer(
    (project, session) =>
      call<PolicyOut>(
        session,
        `/api/v1/projects/${project}/policies/${encodeURIComponent(name)}/versions/${version}/activate`,
        { method: "POST" },
      ),
    `Version ${version} of “${name}” is now the one in force. It applies from the next request.`,
  );
}

export async function rollbackPolicy(
  name: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  return movePointer(
    (project, session) =>
      call<PolicyOut>(
        session,
        `/api/v1/projects/${project}/policies/${encodeURIComponent(name)}/rollback`,
        { method: "POST" },
      ),
    `Rolled “${name}” back to the version before the active one.`,
  );
}

export async function setDefaultPolicy(
  name: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  return movePointer(
    (project, session) =>
      call<PolicyList>(session, `/api/v1/projects/${project}/default-policy`, {
        method: "PUT",
        body: { policy: name },
      }),
    `“${name}” is now the default policy: requests that name none use it.`,
  );
}

export async function setShadowVersion(
  name: string,
  version: number,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  return movePointer(
    (project, session) =>
      call<PolicyList>(session, `/api/v1/projects/${project}/shadow-policy`, {
        method: "PUT",
        body: { policy: name, version },
      }),
    `Observe mode is now evaluating version ${version} of “${name}” beside what is served. It changes no response.`,
  );
}

export async function clearShadowPolicy(
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  return movePointer(
    (project, session) =>
      call<PolicyList>(session, `/api/v1/projects/${project}/shadow-policy`, {
        method: "DELETE",
      }),
    "Observe mode is off.",
  );
}
