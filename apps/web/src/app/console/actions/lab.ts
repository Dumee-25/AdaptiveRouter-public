"use server";

/**
 * Tenax Lab: benchmarks, the playground and evaluation sets.
 *
 * Each action starts from the session (`requireConsoleContext`, through
 * `requireProjectContext` where the project matters) and sends the control API
 * identifiers and the form's fields; the API decides whether the person may do
 * it, validates every value and records an audit event. A run is queued, not
 * executed, here: the Lab worker runs it, off the gateway's request path.
 *
 * The playground's answer is returned once, in the action's result, and kept
 * nowhere: not in a URL, a cookie, storage or a cache.
 */
import { refresh } from "next/cache";
import { redirect } from "next/navigation";

import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import type {
  BenchmarkOut,
  EvaluationRunOut,
  EvaluationSetDetail,
  EvaluationSetOut,
  PlaygroundResult,
} from "@/lib/control-api.types";
import { call, requireConsoleContext, requireProjectContext } from "@/lib/dal";
import {
  readBenchmark,
  readEvaluationRun,
  readEvaluationSet,
  readItems,
  readPlayground,
} from "@/lib/lab";
import { PERMISSIONS } from "@/lib/permissions";
import { text } from "@/lib/form";

/** The playground calls a model; give it longer than an ordinary API call. */
const PLAYGROUND_TIMEOUT_MS = 150_000;

function refused(what: string): ActionState {
  return {
    status: "error",
    message: `Your role does not permit ${what}.`,
  };
}

function invalid(errors: string[]): ActionState {
  return {
    status: "error",
    message: "Some fields need attention.",
    details: errors,
  };
}

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

function checkedId(id: string): string {
  if (!UUID.test(id)) throw new Error("Not an identifier.");
  return id;
}

export async function startBenchmark(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.labRun)) return refused("starting Lab runs");
  const read = readBenchmark(formData);
  if (!read.ok) return invalid(read.errors);
  if (read.value.kind === "live" && !context.can(PERMISSIONS.labRunLive))
    return refused("starting live runs, which call models and can be billed");
  let run: BenchmarkOut;
  try {
    run = await call<BenchmarkOut>(
      context.session,
      `/api/v1/projects/${context.project.id}/lab/benchmarks`,
      { method: "POST", body: read.value },
    );
  } catch (error) {
    return failure(error);
  }
  redirect(`/console/lab/runs/${run.id}`);
}

export async function rerunBenchmark(
  runId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.labRun)) return refused("starting Lab runs");
  let run: BenchmarkOut;
  try {
    run = await call<BenchmarkOut>(
      context.session,
      `/api/v1/lab/benchmarks/${checkedId(runId)}/rerun`,
      {
        method: "POST",
        body: { confirm_billable: formData.get("confirm_billable") !== null },
      },
    );
  } catch (error) {
    return failure(error);
  }
  redirect(`/console/lab/runs/${run.id}`);
}

/** What the playground form shows: the answer, once, with how it was routed. */
export type PlaygroundState =
  | { status: "idle" }
  | { status: "error"; message: string; details?: string[] }
  | { status: "done"; result: PlaygroundResult };

export async function callPlayground(
  _previous: PlaygroundState,
  formData: FormData,
): Promise<PlaygroundState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.labRun)) {
    return {
      status: "error",
      message: "Your role does not permit using the playground.",
    };
  }
  const read = readPlayground(formData);
  if (!read.ok) {
    return {
      status: "error",
      message: "Some fields need attention.",
      details: read.errors,
    };
  }
  try {
    const result = await call<PlaygroundResult>(
      context.session,
      `/api/v1/projects/${context.project.id}/lab/playground`,
      { method: "POST", body: read.value, timeoutMs: PLAYGROUND_TIMEOUT_MS },
    );
    return { status: "done", result };
  } catch (error) {
    const state = failure(error);
    return state.status === "error"
      ? state
      : { status: "error", message: "The call did not complete." };
  }
}

export async function createEvaluationSet(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.evaluationsManage))
    return refused("managing evaluation sets");
  const read = readEvaluationSet(formData);
  if (!read.ok) return invalid(read.errors);
  let created: EvaluationSetOut;
  try {
    created = await call<EvaluationSetOut>(
      context.session,
      `/api/v1/projects/${context.project.id}/evaluation-sets`,
      { method: "POST", body: read.value },
    );
  } catch (error) {
    return failure(error);
  }
  redirect(`/console/lab/evaluations/${created.id}`);
}

export async function versionEvaluationSet(
  setId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.evaluationsManage))
    return refused("managing evaluation sets");
  const items = readItems(
    typeof formData.get("items") === "string"
      ? String(formData.get("items"))
      : "",
  );
  if (!items.ok) return invalid(items.errors);
  const instructions = text(formData, "instructions");
  let updated: EvaluationSetDetail;
  try {
    updated = await call<EvaluationSetDetail>(
      context.session,
      `/api/v1/evaluation-sets/${checkedId(setId)}/items`,
      {
        method: "PUT",
        body: {
          items: items.value,
          ...(instructions === "" ? {} : { instructions }),
        },
      },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    `Uploaded version ${updated.version} (${updated.item_count} items, sealed). Results of earlier versions no longer count for quality gates.`,
  );
}

export async function purgeEvaluationItems(
  setId: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.evaluationsManage))
    return refused("managing evaluation sets");
  try {
    await call<EvaluationSetDetail>(
      context.session,
      `/api/v1/evaluation-sets/${checkedId(setId)}/items`,
      { method: "DELETE" },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    "Deleted the items. The recorded results stay; upload a new version to run again.",
  );
}

export async function startEvaluationRun(
  setId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.evaluationsManage))
    return refused("starting evaluation runs");
  const read = readEvaluationRun(formData);
  if (!read.ok) return invalid(read.errors);
  let run: EvaluationRunOut;
  try {
    run = await call<EvaluationRunOut>(
      context.session,
      `/api/v1/evaluation-sets/${checkedId(setId)}/runs`,
      { method: "POST", body: read.value },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    `Queued: ${run.targets.length} deployment(s), at most ${run.max_spend_usd} US$. The Lab worker records a quality result for each deployment it finishes.`,
  );
}
