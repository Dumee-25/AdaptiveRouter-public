"use server";

/**
 * Project budgets: daily and monthly spend limits the gateway enforces.
 *
 * Each action starts from the session (`requireProjectContext`) and sends the
 * control API identifiers and the form's fields; the API decides whether the
 * person may do it and validates every value.
 */
import { refresh } from "next/cache";

import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import type { BudgetOut } from "@/lib/control-api.types";
import { call, requireProjectContext } from "@/lib/dal";
import { PERMISSIONS } from "@/lib/permissions";
import { readBudgetChange, readNewBudget } from "@/lib/spend-form";

const NOT_PERMITTED: ActionState = {
  status: "error",
  message: "Your role does not permit changing budgets.",
};

function invalid(errors: string[]): ActionState {
  return {
    status: "error",
    message: "Some fields need attention.",
    details: errors,
  };
}

export async function createBudget(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.budgetsManage)) return NOT_PERMITTED;
  const read = readNewBudget(formData);
  if (!read.ok) return invalid(read.errors);
  let created: BudgetOut;
  try {
    created = await call<BudgetOut>(
      context.session,
      `/api/v1/projects/${context.project.id}/budgets`,
      { method: "POST", body: read.value },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done(
    created.limit_mode === "hard"
      ? `Created a ${created.period} budget. The gateway enforces it from the next request.`
      : `Created a ${created.period} budget. It is reported, and never refuses a request.`,
  );
}

export async function updateBudget(
  budgetId: string,
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.budgetsManage)) return NOT_PERMITTED;
  const url = `/api/v1/projects/${context.project.id}/budgets/${budgetId}`;
  let current: BudgetOut | undefined;
  try {
    const list = await call<{ data: BudgetOut[] }>(
      context.session,
      `/api/v1/projects/${context.project.id}/budgets`,
    );
    current = list.data.find((budget) => budget.id === budgetId);
  } catch (error) {
    return failure(error);
  }
  if (current === undefined) {
    return { status: "error", message: "That budget no longer exists." };
  }
  const read = readBudgetChange(formData, current);
  if (!read.ok) return invalid(read.errors);
  if (Object.keys(read.value).length === 0) return done("Nothing changed.");
  try {
    await call<BudgetOut>(context.session, url, {
      method: "PATCH",
      body: read.value,
    });
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done("Saved. The gateway applies it from the next request.");
}

export async function deleteBudget(
  budgetId: string,
  _previous: ActionState,
  _formData: FormData,
): Promise<ActionState> {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.budgetsManage)) return NOT_PERMITTED;
  try {
    await call<void>(
      context.session,
      `/api/v1/projects/${context.project.id}/budgets/${budgetId}`,
      { method: "DELETE" },
    );
  } catch (error) {
    return failure(error);
  }
  refresh();
  return done("Deleted. Spend for that period is no longer limited.");
}
