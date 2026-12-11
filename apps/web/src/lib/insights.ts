/**
 * Pure helpers for the Insights pages: windows, labels and chart scales.
 *
 * Nothing here invents a number. Every value shown comes from the control API,
 * which reads it from the gateway's records; these functions only choose words,
 * symbols and axis ticks for it.
 */
import type { Presentation } from "@/lib/status";

/** The windows the pages offer. The API accepts any window up to 31 days. */
export const RANGES = [
  { id: "1h", label: "Last hour", hours: 1 },
  { id: "24h", label: "Last 24 hours", hours: 24 },
  { id: "7d", label: "Last 7 days", hours: 24 * 7 },
  { id: "30d", label: "Last 30 days", hours: 24 * 30 },
] as const;

export type RangeId = (typeof RANGES)[number]["id"];
export type Range = (typeof RANGES)[number];

type Param = string | string[] | undefined;

export function rangeOf(value: Param, fallback: RangeId = "24h"): Range {
  const id = typeof value === "string" ? value : fallback;
  return (
    RANGES.find((range) => range.id === id) ??
    RANGES.find((range) => range.id === fallback)!
  );
}

/** The window's start, as the API expects it (UTC, ISO 8601). */
export function sinceFor(range: Range, now: Date): string {
  return new Date(now.getTime() - range.hours * 3_600_000).toISOString();
}

/** A value from the URL only if it is one of the allowed ones. */
export function oneOf<T extends string>(
  value: Param,
  allowed: readonly T[],
  fallback: T,
): T {
  return typeof value === "string" &&
    (allowed as readonly string[]).includes(value)
    ? (value as T)
    : fallback;
}

/** A project id from the URL only if it is one of the organization's projects. */
export function projectOf(
  value: Param,
  projects: ReadonlyArray<{ id: string }>,
): string {
  return typeof value === "string" && projects.some((p) => p.id === value)
    ? value
    : "";
}

/** A free-text filter (alias, provider, error code), trimmed and shape-checked. */
export function tokenOf(value: Param, maxLength = 63): string {
  if (typeof value !== "string") return "";
  const text = value.trim();
  return text.length <= maxLength && /^[A-Za-z0-9][A-Za-z0-9._:-]*$/.test(text)
    ? text
    : "";
}

/** A gateway request id (`req_` and 32 hex characters), or "". */
export function requestIdOf(value: Param): string {
  return typeof value === "string" && /^req_[0-9a-f]{32}$/.test(value.trim())
    ? value.trim()
    : "";
}

export function offsetOf(value: Param): number {
  if (typeof value !== "string" || !/^\d{1,6}$/.test(value)) return 0;
  return Number.parseInt(value, 10);
}

/** A link to the same page with some parameters changed ("" removes one). */
export function withParams(
  path: string,
  current: Record<string, string>,
  changes: Record<string, string>,
): string {
  const params = new URLSearchParams();
  for (const [name, value] of Object.entries({ ...current, ...changes })) {
    if (value !== "") params.set(name, value);
  }
  const text = params.toString();
  return text ? `${path}?${text}` : path;
}

// --- words and symbols -------------------------------------------------------------------

const REQUEST_STATUS: Record<string, Presentation> = {
  succeeded: { tone: "ok", symbol: "✓", text: "Succeeded" },
  failed: { tone: "bad", symbol: "×", text: "Failed" },
  rejected: { tone: "bad", symbol: "⊘", text: "Rejected" },
  interrupted: { tone: "warn", symbol: "!", text: "Interrupted" },
  cancelled: { tone: "neutral", symbol: "–", text: "Cancelled" },
  in_progress: { tone: "neutral", symbol: "…", text: "In progress" },
};

export function requestStatus(status: string): Presentation {
  return (
    REQUEST_STATUS[status] ?? { tone: "neutral", symbol: "?", text: status }
  );
}

const ATTEMPT_OUTCOME: Record<string, Presentation> = {
  succeeded: { tone: "ok", symbol: "✓", text: "Succeeded" },
  failed: { tone: "bad", symbol: "×", text: "Failed" },
  interrupted: { tone: "warn", symbol: "!", text: "Interrupted" },
  cancelled: { tone: "neutral", symbol: "–", text: "Cancelled" },
  skipped: { tone: "neutral", symbol: "↷", text: "Skipped" },
};

export function attemptOutcome(outcome: string): Presentation {
  return (
    ATTEMPT_OUTCOME[outcome] ?? { tone: "neutral", symbol: "?", text: outcome }
  );
}

const KINDS: Record<string, string> = {
  initial: "Initial",
  retry: "Retry",
  fallback: "Fallback",
};

export function attemptKind(kind: string): string {
  return KINDS[kind] ?? kind;
}

/** Why a target was passed over without a call (the gateway's fixed vocabulary). */
const SKIPS: Record<string, string> = {
  CIRCUIT_OPEN: "Circuit breaker open",
  CIRCUIT_PROBING: "Circuit breaker probing",
  CONCURRENCY_FULL: "At its concurrency limit",
  RATE_CAP: "At its rate cap",
  BUDGET_INSUFFICIENT: "Budget could not cover it",
  REQUEST_COST_CAP: "Over the request cost cap",
};

export function skipReason(code: string): string {
  return SKIPS[code] ?? code;
}

const SEVERITY: Record<string, Presentation> = {
  critical: { tone: "bad", symbol: "×", text: "Critical" },
  warning: { tone: "warn", symbol: "!", text: "Warning" },
  info: { tone: "neutral", symbol: "i", text: "Note" },
};

export function alertSeverity(severity: string): Presentation {
  return SEVERITY[severity] ?? { tone: "neutral", symbol: "?", text: severity };
}

/** How a cost was arrived at, in words. */
export function costSource(source: string, uncertain: boolean): string {
  if (uncertain) return "Upper bound: usage was not reported (uncertain)";
  if (source === "calculated_from_reported_usage") {
    return "Calculated from reported usage and the rate card";
  }
  return source;
}

/** `1,284`, `12.9K`, `4.2M`: counts for tiles and axes. */
export function formatCount(value: number): string {
  if (!Number.isFinite(value)) return "—";
  const magnitude = Math.abs(value);
  if (magnitude < 10_000) return Math.round(value).toLocaleString("en-US");
  if (magnitude < 1_000_000) return `${trim(value / 1_000)}K`;
  return `${trim(value / 1_000_000)}M`;
}

function trim(value: number): string {
  const text = value >= 100 ? value.toFixed(0) : value.toFixed(1);
  return text.replace(/\.0$/, "");
}

export function formatPercent(value: string | null | undefined): string {
  return value === null || value === undefined ? "—" : `${value}%`;
}

/** A token count with its provenance: `1,200 reported + ≤ 4,096 upper bound`. */
export function formatTokens(reported: number, upperBound: number): string {
  if (upperBound === 0) return formatCount(reported);
  return `${formatCount(reported)} reported + ≤ ${formatCount(upperBound)} upper bound`;
}

// --- chart scales ------------------------------------------------------------------------

/** A clean axis maximum at or above ``value``: 1, 2 or 5 times a power of ten. */
export function niceMax(value: number): number {
  if (!(value > 0)) return 1;
  const power = 10 ** Math.floor(Math.log10(value));
  for (const step of [1, 2, 5, 10]) {
    if (step * power >= value) return step * power;
  }
  return 10 * power;
}

/** Evenly spaced ticks from 0 to ``max`` inclusive. */
export function ticks(max: number, count = 4): number[] {
  return Array.from({ length: count + 1 }, (_, index) => (max * index) / count);
}

/** Request counts of one bucket, grouped the way the volume chart stacks them. */
export interface Outcomes {
  succeeded: number;
  notSucceeded: number;
  inProgress: number;
}

export function outcomesOf(byStatus: Record<string, number>): Outcomes {
  const succeeded = byStatus.succeeded ?? 0;
  const inProgress = byStatus.in_progress ?? 0;
  const total = Object.values(byStatus).reduce((sum, count) => sum + count, 0);
  return {
    succeeded,
    inProgress,
    notSucceeded: total - succeeded - inProgress,
  };
}

/** An axis label for a bucket start: `09:00` for hours, `Oct 13` for days. */
export function bucketLabel(iso: string, bucket: "hour" | "day"): string {
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return iso;
  if (bucket === "hour") return moment.toISOString().slice(11, 16);
  const month = moment.toLocaleString("en-US", {
    month: "short",
    timeZone: "UTC",
  });
  return `${month} ${moment.getUTCDate()}`;
}

/** Decimal strings as numbers for drawing only; the text always shows the string. */
export function amount(value: string | null | undefined): number {
  if (value === null || value === undefined) return 0;
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : 0;
}
