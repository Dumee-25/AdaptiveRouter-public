/**
 * The budget and key-limit forms: from what was typed to what the control API takes.
 *
 * Pure functions, so the rules are tested without a browser or a server. As in
 * the deployment form, a field that is not a whole number is reported here and
 * never sent: `JSON.stringify(NaN)` is `null`, which would quietly remove a
 * limit instead of refusing the input. Amounts stay text, so no precision is
 * lost on the way to the API, which validates them.
 */
import type {
  BudgetCreate,
  BudgetUpdate,
  KeyLimits,
} from "@/lib/control-api.types";
import { optionalDecimal, optionalInt, text } from "@/lib/form";

export type Read<T> = { ok: true; value: T } | { ok: false; errors: string[] };

export const PERIODS = [
  ["daily", "Daily"],
  ["monthly", "Monthly"],
] as const satisfies ReadonlyArray<readonly [BudgetCreate["period"], string]>;

export const MODES = [
  ["hard", "Hard: refuse requests that would go over"],
  ["soft", "Soft: never refuse, only report"],
] as const satisfies ReadonlyArray<
  readonly [NonNullable<BudgetCreate["limit_mode"]>, string]
>;

function wholeNumber(
  form: FormData,
  name: string,
  label: string,
  errors: string[],
): number | null {
  const value = optionalInt(form, name);
  if (value !== null && (!Number.isSafeInteger(value) || value < 1)) {
    errors.push(`${label} must be a whole number of at least 1, or empty.`);
    return null;
  }
  return value;
}

function choice<T extends string>(
  value: string,
  options: ReadonlyArray<readonly [T, string]>,
): T | null {
  return options.find(([option]) => option === value)?.[0] ?? null;
}

/** The three limits, all sent each time: an empty field removes that limit. */
export function readKeyLimits(form: FormData): Read<KeyLimits> {
  const errors: string[] = [];
  const value: KeyLimits = {
    rate_limit_rpm: wholeNumber(
      form,
      "rate_limit_rpm",
      "Requests per minute",
      errors,
    ),
    rate_limit_tpm: wholeNumber(
      form,
      "rate_limit_tpm",
      "Tokens per minute",
      errors,
    ),
    max_concurrent_requests: wholeNumber(
      form,
      "max_concurrent_requests",
      "Requests at once",
      errors,
    ),
  };
  return errors.length > 0 ? { ok: false, errors } : { ok: true, value };
}

function threshold(form: FormData, errors: string[]): number | null {
  const value = optionalInt(form, "alert_threshold_percent");
  if (
    value !== null &&
    (!Number.isSafeInteger(value) || value < 1 || value > 100)
  ) {
    errors.push(
      "The alert threshold must be a whole percentage from 1 to 100.",
    );
    return null;
  }
  return value;
}

export function readNewBudget(form: FormData): Read<BudgetCreate> {
  const errors: string[] = [];
  const period = choice(text(form, "period"), PERIODS);
  if (period === null) errors.push("Choose a daily or a monthly budget.");
  const mode = choice(text(form, "limit_mode"), MODES);
  if (mode === null) errors.push("Choose whether the budget is hard or soft.");
  const limit = optionalDecimal(form, "limit_usd");
  if (limit === null) errors.push("Give the limit in US dollars.");
  const alert = threshold(form, errors);
  if (errors.length > 0 || period === null || mode === null || limit === null) {
    return { ok: false, errors };
  }
  return {
    ok: true,
    value: {
      period,
      limit_usd: limit,
      limit_mode: mode,
      ...(alert === null ? {} : { alert_threshold_percent: alert }),
    },
  };
}

/** Only what changed, so an unchanged save writes no audit event. */
export function readBudgetChange(
  form: FormData,
  current: {
    limit_usd: string;
    limit_mode: string;
    alert_threshold_percent: number;
  },
): Read<BudgetUpdate> {
  const errors: string[] = [];
  const limit = optionalDecimal(form, "limit_usd");
  if (limit === null) errors.push("Give the limit in US dollars.");
  const mode = choice(text(form, "limit_mode"), MODES);
  if (mode === null) errors.push("Choose whether the budget is hard or soft.");
  const alert = threshold(form, errors);
  if (errors.length > 0) return { ok: false, errors };

  const value: BudgetUpdate = {};
  if (limit !== null && Number(limit) !== Number(current.limit_usd)) {
    value.limit_usd = limit;
  }
  if (mode !== null && mode !== current.limit_mode) value.limit_mode = mode;
  if (alert !== null && alert !== current.alert_threshold_percent) {
    value.alert_threshold_percent = alert;
  }
  return { ok: true, value };
}
