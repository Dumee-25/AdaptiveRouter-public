/**
 * Canaries, live shadow and calibration in the console: how their numbers are
 * worded, and what their forms send.
 *
 * Pure functions, so the rules are tested without a browser or a server. Nothing
 * here computes a result: rates, differences and intervals come from the control
 * API. What this file decides is that a difference is never shown without its
 * interval, and that "not shown" is never worded as "no difference".
 */
import type {
  CanaryCreate,
  CanaryOut,
  LiveShadowApprove,
  LiveShadowState,
  RateInterval,
} from "@/lib/control-api.types";
import { checked, optionalDecimal, optionalInt, text } from "@/lib/form";
import { formatDuration, formatUsd } from "@/lib/format";
import type { Presentation } from "@/lib/status";

export type Read<T> = { ok: true; value: T } | { ok: false; errors: string[] };

const NO_DATA = "no data";
/** As the control API enforces them. */
export const MAX_CANARY_PERCENT = 50;
export const MAX_SHADOW_PERCENT = 50;
export const MAX_SHADOW_DAYS = 30;

type Number_ = number | null | undefined;

/** A rate from 0 to 1 as "12.5%". */
export function rate(value: Number_): string {
  return value === null || value === undefined
    ? NO_DATA
    : `${(value * 100).toFixed(1)}%`;
}

function sign(value: number): string {
  return value > 0 ? "+" : value < 0 ? "−" : "";
}

/** A difference of two rates, in percentage points: "+13.8 points". */
export function points(value: Number_): string {
  if (value === null || value === undefined) return NO_DATA;
  return `${sign(value)}${Math.abs(value * 100).toFixed(1)} points`;
}

export function pointsInterval(interval: RateInterval | null | undefined) {
  if (!interval) return "no interval";
  const bound = (value: number) =>
    `${sign(value)}${Math.abs(value * 100).toFixed(1)}`;
  return `95% interval ${bound(interval.lower)} to ${bound(interval.upper)}`;
}

export function rateInterval(interval: RateInterval | null | undefined) {
  if (!interval) return "no interval";
  return `95% interval ${rate(interval.lower)} to ${rate(interval.upper)}`;
}

/** Signed milliseconds: "+40 ms". */
export function signedDuration(value: Number_): string {
  if (value === null || value === undefined) return NO_DATA;
  return `${sign(value)}${formatDuration(Math.abs(value))}`;
}

export function durationInterval(interval: RateInterval | null | undefined) {
  if (!interval) return "too few pairs for an interval";
  return `95% interval ${signedDuration(interval.lower)} to ${signedDuration(interval.upper)}`;
}

/** A signed decimal string from the API as dollars: "−$0.003". */
export function signedUsd(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return NO_DATA;
  if (value.startsWith("-")) return `−${formatUsd(value.slice(1))}`;
  return `${Number(value) === 0 ? "" : "+"}${formatUsd(value)}`;
}

/** What a paired comparison established. */
export function findingLabel(finding: string): Presentation {
  if (finding === "higher")
    return { tone: "ok", symbol: "▲", text: "Higher than the reference" };
  if (finding === "lower")
    return { tone: "bad", symbol: "▼", text: "Lower than the reference" };
  return { tone: "neutral", symbol: "?", text: "No difference shown" };
}

/** Whether a prediction fits what was measured. */
export function consistency(value: boolean | null | undefined): Presentation {
  if (value === null || value === undefined)
    return { tone: "neutral", symbol: "?", text: "Too little to judge" };
  return value
    ? { tone: "ok", symbol: "✓", text: "Consistent" }
    : { tone: "warn", symbol: "≠", text: "Off" };
}

const CANARY_STATUS: Record<string, Presentation> = {
  running: { tone: "warn", symbol: "↻", text: "Running" },
  promoted: { tone: "ok", symbol: "✓", text: "Promoted" },
  rolled_back: { tone: "bad", symbol: "↩", text: "Rolled back" },
  stopped: { tone: "neutral", symbol: "■", text: "Stopped" },
};

export function canaryStatus(status: string): Presentation {
  return (
    CANARY_STATUS[status] ?? { tone: "neutral", symbol: "?", text: status }
  );
}

const CANARY_STATE: Record<string, Presentation> = {
  collecting: {
    tone: "neutral",
    symbol: "…",
    text: "Collecting: too few requests to judge",
  },
  within_guardrails: { tone: "ok", symbol: "✓", text: "Within guardrails" },
  breached: { tone: "bad", symbol: "!", text: "Guardrail breached" },
};

export function canaryState(state: string): Presentation {
  return CANARY_STATE[state] ?? { tone: "neutral", symbol: "?", text: state };
}

const REASONS: Record<string, string> = {
  FAILURE_RATE: "the candidate failed more often than allowed",
  LATENCY_P95: "the candidate was slower than allowed",
  MEAN_COST: "the candidate cost more per request than allowed",
  POLICY_MOVED: "the policy's active version was changed",
  STOPPED: "a person stopped it",
  PROMOTED: "the candidate became the active version",
};

/** Why a canary ended or is in breach, in words; an unknown code is shown as it is. */
export function canaryReason(code: string): string {
  return REASONS[code.replace(/^GUARDRAIL_/, "")] ?? code;
}

export interface CanaryServing {
  tone: "ok" | "warn";
  message: string;
}

/** Whether the candidate really gets its share now. */
export function canaryServing(canary: CanaryOut): CanaryServing {
  if (canary.candidate_served)
    return {
      tone: "ok",
      message: `About ${canary.percent}% of routed requests are decided by v${canary.candidate_version}.`,
    };
  return {
    tone: "warn",
    message: canary.checked_at
      ? "The guardrails have not been checked in the last two minutes, so the gateway sends everything to the active version until they are."
      : "Waiting for the first guardrail check. Until then the active version serves everything.",
  };
}

export type LiveShadowPhase = "no_policy" | "not_approved" | "expired" | "on";

export function liveShadowPhase(state: LiveShadowState): LiveShadowPhase {
  if (!state.shadow_policy) return "no_policy";
  if (!state.approval) return "not_approved";
  return state.approval.expired ? "expired" : "on";
}

// --- forms ---------------------------------------------------------------------------------

function whole(
  form: FormData,
  name: string,
  label: string,
  [low, high]: [number, number],
  errors: string[],
): number {
  const value = optionalInt(form, name);
  if (
    value === null ||
    !Number.isSafeInteger(value) ||
    value < low ||
    value > high
  ) {
    errors.push(`${label} must be a whole number from ${low} to ${high}.`);
    return low;
  }
  return value;
}

/** A percentage typed as "2" or "2.5", as the fraction the API takes. */
function fraction(typed: string): string | null {
  if (!/^\d{1,3}(\.\d{1,2})?$/.test(typed) || Number(typed) > 100) return null;
  return (Number(typed) / 100).toFixed(4);
}

function ratio(
  form: FormData,
  name: string,
  label: string,
  errors: string[],
): string | null {
  const value = text(form, name);
  if (value === "") return null; // not judged
  if (!/^\d+(\.\d{1,2})?$/.test(value) || Number(value) < 1) {
    errors.push(`${label} must be a number of at least 1, or empty.`);
    return null;
  }
  return value;
}

export function readCanary(form: FormData): Read<CanaryCreate> {
  const errors: string[] = [];
  const version = optionalInt(form, "candidate_version");
  if (version === null || !Number.isSafeInteger(version) || version < 1)
    errors.push("Choose the version to try.");
  const percent = whole(
    form,
    "percent",
    "The share",
    [1, MAX_CANARY_PERCENT],
    errors,
  );
  const minSamples = whole(
    form,
    "min_samples",
    "Requests per arm",
    [10, 10_000],
    errors,
  );
  const failures = fraction(text(form, "max_failure_increase"));
  if (failures === null)
    errors.push("The allowed failure increase must be from 0 to 100 points.");
  const latency = ratio(form, "max_latency_ratio", "The latency limit", errors);
  const cost = ratio(form, "max_cost_ratio", "The cost limit", errors);
  if (errors.length > 0 || version === null || failures === null)
    return { ok: false, errors };
  return {
    ok: true,
    value: {
      candidate_version: version,
      percent,
      guardrails: {
        min_samples: minSamples,
        max_failure_rate_increase: failures,
        max_latency_p95_ratio: latency,
        max_mean_cost_ratio: cost,
      },
    },
  };
}

export function readCanaryPercent(form: FormData): Read<number> {
  const errors: string[] = [];
  const value = whole(
    form,
    "percent",
    "The share",
    [1, MAX_CANARY_PERCENT],
    errors,
  );
  return errors.length > 0 ? { ok: false, errors } : { ok: true, value };
}

/** Both confirmations are required here too: an unticked box never becomes `true`. */
export function readLiveShadow(form: FormData): Read<LiveShadowApprove> {
  const errors: string[] = [];
  const percent = whole(
    form,
    "sample_percent",
    "The share",
    [1, MAX_SHADOW_PERCENT],
    errors,
  );
  const days = whole(
    form,
    "expires_in_days",
    "The number of days",
    [1, MAX_SHADOW_DAYS],
    errors,
  );
  const limit = optionalDecimal(form, "daily_limit_usd");
  if (limit === null) errors.push("Give a daily limit in US dollars.");
  const billable = checked(form, "confirm_billable");
  if (!billable) errors.push("Confirm that the extra calls are billed.");
  const sharing = checked(form, "confirm_content_sharing");
  if (!sharing)
    errors.push(
      "Confirm that copies of application requests are sent to the other model.",
    );
  if (errors.length > 0 || limit === null) return { ok: false, errors };
  return {
    ok: true,
    value: {
      sample_percent: percent,
      expires_in_days: days,
      daily_limit_usd: limit,
      confirm_billable: billable,
      confirm_content_sharing: sharing,
    },
  };
}
