/**
 * Tenax Lab in the console: how runs are labelled, how their reports are read,
 * and what the Lab forms send.
 *
 * Pure functions, so the rules are tested without a browser or a server. Every
 * number on a Lab page comes from the control API's stored report; nothing here
 * computes a result. The one thing this file insists on is the label: a run's
 * numbers are `simulated`, `replayed` or `live measured`, and that word travels
 * with them everywhere they are shown.
 */
import type {
  BenchmarkCreate,
  EvaluationRunCreate,
  EvaluationSetCreate,
  ItemIn,
  PlaygroundCall,
} from "@/lib/control-api.types";
import { checked, optionalDecimal, optionalInt, text } from "@/lib/form";
import type { Presentation } from "@/lib/status";

export type Read<T> = { ok: true; value: T } | { ok: false; errors: string[] };

type Kind = BenchmarkCreate["kind"];

const KIND_LABELS: Record<Kind, Presentation> = {
  simulated: { tone: "neutral", symbol: "≈", text: "Simulated" },
  replayed: { tone: "neutral", symbol: "↺", text: "Replayed" },
  live: { tone: "neutral", symbol: "●", text: "Live measured" },
};

/** The run's label, as words and a symbol. */
export function kindLabel(kind: string): Presentation {
  return (
    KIND_LABELS[kind as Kind] ?? { tone: "neutral", symbol: "?", text: kind }
  );
}

export const KIND_EXPLANATIONS: Record<Kind, string> = {
  simulated:
    "The router decides each sample; outcomes are drawn from the deployments' declared priors with a recorded seed. Not measurements. Calls nothing and costs nothing.",
  replayed:
    "Recorded requests from a window are decided again under each policy. Where a policy chose what really served, the recorded outcome is shown as measured; elsewhere the outcome is unknown and cost and latency are estimates. Calls nothing.",
  live: "Every sample is a real call through the gateway to deployments on the operator's Lab list: metered, charged to budgets and recorded in the ledger with origin “lab”.",
};

const RUN_STATUS: Record<string, Presentation> = {
  queued: { tone: "neutral", symbol: "…", text: "Queued" },
  running: { tone: "warn", symbol: "↻", text: "Running" },
  succeeded: { tone: "ok", symbol: "✓", text: "Finished" },
  failed: { tone: "bad", symbol: "×", text: "Failed" },
};

export function runStatus(status: string): Presentation {
  return RUN_STATUS[status] ?? { tone: "neutral", symbol: "?", text: status };
}

const MEASUREMENT: Record<string, string> = {
  simulated: "simulated",
  estimated: "estimated",
  measured: "measured",
};

export function measurementText(value: string): string {
  return MEASUREMENT[value] ?? value;
}

const OUTCOME: Record<string, Presentation> = {
  succeeded: { tone: "ok", symbol: "✓", text: "Succeeded" },
  failed: { tone: "bad", symbol: "×", text: "Failed" },
  rejected: { tone: "warn", symbol: "⊘", text: "No eligible deployment" },
  unknown: { tone: "neutral", symbol: "?", text: "Unknown" },
  pass: { tone: "ok", symbol: "✓", text: "Pass" },
  fail: { tone: "bad", symbol: "×", text: "Fail" },
  error: { tone: "bad", symbol: "!", text: "Error" },
  refused: { tone: "warn", symbol: "⊘", text: "Refused" },
};

export function outcomeLabel(value: string): Presentation {
  return OUTCOME[value] ?? { tone: "neutral", symbol: "?", text: value };
}

/** Whether the page should keep refreshing: something is still to come. */
export function inProgress(status: string): boolean {
  return status === "queued" || status === "running";
}

// --- the stored report ---------------------------------------------------------------------

export interface Distribution {
  p50: number | null;
  p95: number | null;
  samples: number;
}

export interface PolicySummary {
  samples: number;
  outcomes: Record<string, number>;
  success_rate: string | null;
  latency_ms: Distribution;
  ttfb_ms: Distribution;
  fallback_rate: string | null;
  mean_attempts: string | null;
  cost: {
    calculated_usd: string;
    upper_bound_usd: string;
    uncertain: boolean;
    samples: number;
    mean_per_success_usd: string | null;
  };
  quality: { samples: number; passed: number; pass_rate: string | null } | null;
  selections: Record<string, number>;
  served: Record<string, number>;
  measurement: Record<string, number>;
  errors: Record<string, number>;
  // Each repetition and the spread between them; null for one repetition.
  repetitions?: RepetitionSpread | null;
}

export interface Range {
  min: string;
  max: string;
}

export interface RepetitionSpread {
  runs: {
    repetition: number;
    samples: number;
    success_rate: string | null;
    latency_ms: Distribution;
  }[];
  spread: {
    success_rate: Range | null;
    p50_ms: Range | null;
    p95_ms: Range | null;
  };
}

export interface ReportPolicy {
  key: string;
  label: string;
  kind: string;
  name: string;
  version: number | null;
  strategy: string | null;
  allowed_model_aliases: string[];
  eligibility: Record<string, unknown> | null;
  attempts: Record<string, unknown> | null;
  summary: PolicySummary;
}

export interface ReportDeployment {
  alias: string;
  deployment_name: string | null;
  model_id: string | null;
  provider: string;
  capability_version: number;
  rate_card: {
    rate_card_id: string | null;
    source: string;
    verified: boolean;
    input_per_million_usd: string;
    output_per_million_usd: string;
  } | null;
  latency_prior: {
    source: string;
    verified: boolean;
    ttfb_ms: number;
    ms_per_output_token: string;
  } | null;
  reliability: number | null;
}

/** A 95% interval, in the unit of the number beside it. */
export interface Interval {
  lower: number;
  upper: number;
}

interface PassRate {
  passed: number;
  rate: number;
  interval: Interval;
}

/** Two policies on the same cases. Differences are policy minus reference. */
export interface PairedRate {
  cases: number;
  reference: PassRate;
  policy: PassRate;
  only_reference: number;
  only_policy: number;
  difference: number | null;
  interval: Interval | null;
  p_value: number;
  finding: string;
}

export interface PolicyFailures {
  policy_wrong: number;
  how: { wrong_answer: number; call_failed: number; refused: number };
  regressions: {
    case_id: string;
    task_class: string;
    how: string;
    error_code: string | null;
    served_alias: string | null;
  }[];
  regression_count: number;
  improvement_count: number;
  by_task_class: {
    task_class: string;
    cases: number;
    reference_correct: number;
    policy_correct: number;
  }[];
}

export interface ComparedPolicy {
  key: string;
  success: PairedRate | null;
  quality: PairedRate | null;
  latency: {
    pairs: number;
    median_difference_ms: number | null;
    interval: Interval | null;
  };
  cost: {
    pairs: number;
    median_difference_usd: string | null;
    interval_usd: { lower: string; upper: string } | null;
    uncertain_pairs: number;
  };
  failures: PolicyFailures | null;
  constraints: {
    kept: boolean;
    loosened: { path: string; message: string }[];
  };
  improvement_shown: boolean;
}

export interface PriorCheck {
  alias: string;
  deployment_id: string;
  evaluation_set: string;
  evaluation_set_version: number;
  prior: { rate: number; samples: number; interval: Interval };
  measured: { rate: number; samples: number; interval: Interval };
  difference: number | null;
  interval: Interval | null;
  consistent: boolean;
}

/** A live run's paired comparison with its first policy (ADR 0048). */
export interface Comparison {
  reference: string;
  held_out: { status: string; overlapping_cases_left_out: number };
  policies: ComparedPolicy[];
  calibration: PriorCheck[];
  notes: string[];
}

const HOW_WRONG: Record<string, string> = {
  wrong_answer: "wrong answer",
  call_failed: "the call failed",
  refused: "no eligible deployment",
};

export function howWrong(how: string): string {
  return HOW_WRONG[how] ?? how;
}

export interface LabReport {
  kind: string;
  label: string;
  sample_size: number;
  policies: ReportPolicy[];
  snapshot: {
    captured_at: string;
    digest: string;
    deployments: ReportDeployment[];
  };
  cost_estimator: Record<string, unknown>;
  caveats: string[];
  reproducibility: string;
  results_digest: string;
  decisions_digest: string;
  window: Record<string, unknown> | null;
  // Null for simulated and replayed runs, and for runs made before Phase 8.
  comparison: Comparison | null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * The report as the console uses it, or null when it is missing or not the shape
 * this console knows (an older or newer report is then shown only as its export).
 */
export function readReport(value: unknown): LabReport | null {
  if (!isRecord(value)) return null;
  const { policies, snapshot, caveats } = value;
  if (
    !Array.isArray(policies) ||
    !isRecord(snapshot) ||
    !Array.isArray(snapshot.deployments) ||
    !Array.isArray(caveats) ||
    typeof value.label !== "string"
  ) {
    return null;
  }
  for (const policy of policies) {
    if (!isRecord(policy) || !isRecord(policy.summary)) return null;
    const summary = policy.summary;
    if (
      !isRecord(summary.cost) ||
      !isRecord(summary.latency_ms) ||
      !isRecord(summary.outcomes)
    ) {
      return null;
    }
  }
  return {
    ...(value as unknown as LabReport),
    comparison: readComparison(value.comparison),
  };
}

/** The comparison, or null when there is none or it is not the shape shown here. */
function readComparison(value: unknown): Comparison | null {
  if (
    !isRecord(value) ||
    !isRecord(value.held_out) ||
    !Array.isArray(value.policies) ||
    !Array.isArray(value.calibration) ||
    !Array.isArray(value.notes)
  ) {
    return null;
  }
  const readable = value.policies.every(
    (policy) =>
      isRecord(policy) &&
      isRecord(policy.latency) &&
      isRecord(policy.cost) &&
      isRecord(policy.constraints),
  );
  return readable ? (value as unknown as Comparison) : null;
}

/** "0.6667" as "66.7%", or "no data". */
export function ratePercent(value: string | null | undefined): string {
  if (value === null || value === undefined) return "no data";
  const number = Number(value);
  if (!Number.isFinite(number)) return "no data";
  return `${(number * 100).toFixed(1)}%`;
}

/** Calculated plus upper bound, written with "≤" when any of it is an upper bound. */
export function totalCost(cost: PolicySummary["cost"]): {
  total: string;
  uncertain: boolean;
} {
  const total = Number(cost.calculated_usd) + Number(cost.upper_bound_usd);
  return { total: String(total), uncertain: cost.uncertain };
}

// --- forms ---------------------------------------------------------------------------------

export const BASELINES = [
  ["cheapest", "Cheapest"],
  ["fastest", "Fastest"],
  ["priority", "Priority order"],
  ["fixed", "One alias"],
] as const;

type Baseline = (typeof BASELINES)[number][0];

const NAME = /^[a-z0-9][a-z0-9._-]{0,62}$/;

function policyRef(value: string): { name: string; version?: number } | null {
  const match = /^([a-z0-9][a-z0-9._-]{0,62})(?:@(\d{1,6}))?$/.exec(value);
  if (!match || match[1] === undefined) return null;
  return match[2] === undefined
    ? { name: match[1] }
    : { name: match[1], version: Number(match[2]) };
}

/** `2026-12-01T10:00` from a datetime-local field, read as UTC. */
function utcInstant(value: string): string | null {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(value)) return null;
  return `${value}:00Z`;
}

export function readBenchmark(form: FormData): Read<BenchmarkCreate> {
  const errors: string[] = [];
  const kind = text(form, "kind") as Kind;
  if (!(kind in KIND_LABELS)) errors.push("Choose how the run is measured.");
  const name = text(form, "name");
  if (name === "") errors.push("Give the run a name.");

  const policies = form
    .getAll("policy")
    .map((value) => (typeof value === "string" ? value.trim() : ""))
    .filter((value) => value !== "");
  const refs = policies.map(policyRef);
  if (refs.length === 0) errors.push("Choose at least one policy to compare.");
  if (refs.some((ref) => ref === null)) errors.push("A policy is not valid.");

  const baselines: BenchmarkCreate["baselines"] = [];
  for (const [strategy] of BASELINES) {
    if (!checked(form, `baseline_${strategy}`)) continue;
    if (strategy === "fixed") {
      const alias = text(form, "baseline_fixed_alias");
      if (!NAME.test(alias)) {
        errors.push("The one-alias baseline needs an alias.");
        continue;
      }
      baselines.push({ strategy, alias });
    } else {
      baselines.push({ strategy: strategy as Exclude<Baseline, "fixed"> });
    }
  }

  const value: BenchmarkCreate = {
    kind,
    name,
    policies: refs.filter((ref) => ref !== null),
    baselines,
  };
  const seed = optionalInt(form, "seed");
  if (seed !== null) {
    if (!Number.isSafeInteger(seed) || seed < 0)
      errors.push("The seed must be a whole number of at least 0, or empty.");
    else value.seed = seed;
  }
  const repetitions = optionalInt(form, "repetitions");
  if (repetitions !== null) {
    if (!Number.isSafeInteger(repetitions) || repetitions < 1)
      errors.push("Repetitions must be a whole number of at least 1.");
    else value.repetitions = repetitions;
  }

  if (kind === "replayed") {
    const start = utcInstant(text(form, "window_start"));
    const end = utcInstant(text(form, "window_end"));
    if (start === null || end === null)
      errors.push("A replay needs the start and end of the window (UTC).");
    else value.window = { start, end };
  } else {
    const workload = /^(.+)@(\d+)$/.exec(text(form, "workload"));
    if (!workload || workload[1] === undefined || workload[2] === undefined)
      errors.push("Choose a workload.");
    else value.workload = { name: workload[1], version: Number(workload[2]) };
  }

  if (kind === "live") {
    value.confirm_billable = checked(form, "confirm_billable");
    if (!value.confirm_billable)
      errors.push("Confirm that a live run calls models and may be billed.");
    const limit = optionalDecimal(form, "max_spend_usd");
    if (limit === null) errors.push("A live run needs a spending limit.");
    else value.max_spend_usd = limit;
  }
  return errors.length > 0 ? { ok: false, errors } : { ok: true, value };
}

export function readPlayground(form: FormData): Read<PlaygroundCall> {
  const errors: string[] = [];
  const message = text(form, "message");
  if (message === "") errors.push("Write a message to send.");
  const system = text(form, "system");
  const value: PlaygroundCall = {
    task_class: text(form, "task_class") || "general",
    messages: [
      ...(system === "" ? [] : [{ role: "system" as const, content: system }]),
      { role: "user" as const, content: message },
    ],
    stream: checked(form, "stream"),
  };
  const policy = text(form, "policy");
  if (policy !== "") value.policy = policy;
  const alias = text(form, "alias");
  if (alias !== "") value.alias = alias;
  const maxTokens = optionalInt(form, "max_tokens");
  if (maxTokens !== null) {
    if (!Number.isSafeInteger(maxTokens) || maxTokens < 1)
      errors.push("Maximum tokens must be a whole number of at least 1.");
    else value.max_tokens = maxTokens;
  }
  return errors.length > 0 ? { ok: false, errors } : { ok: true, value };
}

export const SCORING_METHODS = [
  ["exact_match", "Exact match (a label)"],
  ["field_match", "Field match (JSON fields)"],
  ["schema_validity", "Schema validity (JSON shape)"],
] as const;

/**
 * The items, one JSON object per line: `{"input": "...", "expected": ...}`. A
 * line that is not one is reported by number and never sent; its text is not
 * repeated back.
 */
export function readItems(source: string): Read<ItemIn[]> {
  const errors: string[] = [];
  const items: ItemIn[] = [];
  source.split(/\r?\n/).forEach((line, index) => {
    const trimmed = line.trim();
    if (trimmed === "") return;
    let parsed: unknown;
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      errors.push(`Line ${index + 1} is not JSON.`);
      return;
    }
    if (
      !isRecord(parsed) ||
      typeof parsed.input !== "string" ||
      !("expected" in parsed) ||
      Object.keys(parsed).some((key) => key !== "input" && key !== "expected")
    ) {
      errors.push(
        `Line ${index + 1} must be an object with "input" (text) and "expected", and nothing else.`,
      );
      return;
    }
    items.push({ input: parsed.input, expected: parsed.expected });
  });
  if (items.length === 0 && errors.length === 0)
    errors.push("Add at least one item.");
  return errors.length > 0 ? { ok: false, errors } : { ok: true, value: items };
}

export function readEvaluationSet(form: FormData): Read<EvaluationSetCreate> {
  const errors: string[] = [];
  const items = readItems(
    typeof form.get("items") === "string" ? String(form.get("items")) : "",
  );
  if (!items.ok) errors.push(...items.errors);
  const method = text(form, "scoring_method");
  if (!SCORING_METHODS.some(([value]) => value === method))
    errors.push("Choose how answers are scored.");
  const value: EvaluationSetCreate = {
    name: text(form, "name"),
    task_class: text(form, "task_class"),
    scoring_method: method as EvaluationSetCreate["scoring_method"],
    synthetic: checked(form, "synthetic"),
    items: items.ok ? items.value : [],
  };
  const instructions = text(form, "instructions");
  if (instructions !== "") value.instructions = instructions;
  const passBar = optionalDecimal(form, "pass_bar");
  if (passBar !== null) value.pass_bar = passBar;
  const minSamples = optionalInt(form, "min_samples");
  if (minSamples !== null) {
    if (!Number.isSafeInteger(minSamples) || minSamples < 1)
      errors.push("Minimum samples must be a whole number of at least 1.");
    else value.min_samples = minSamples;
  }
  const maxTokens = optionalInt(form, "max_output_tokens");
  if (maxTokens !== null) {
    if (!Number.isSafeInteger(maxTokens) || maxTokens < 1)
      errors.push(
        "Maximum answer tokens must be a whole number of at least 1.",
      );
    else value.max_output_tokens = maxTokens;
  }
  return errors.length > 0 ? { ok: false, errors } : { ok: true, value };
}

export function readEvaluationRun(form: FormData): Read<EvaluationRunCreate> {
  const errors: string[] = [];
  const deployments = form
    .getAll("deployment_id")
    .filter(
      (value): value is string => typeof value === "string" && value !== "",
    );
  if (deployments.length === 0) errors.push("Choose at least one deployment.");
  const confirm = checked(form, "confirm_billable");
  if (!confirm)
    errors.push(
      "Confirm that an evaluation run calls models and may be billed.",
    );
  const limit = optionalDecimal(form, "max_spend_usd");
  if (limit === null) errors.push("Set a spending limit for the run.");
  if (errors.length > 0) return { ok: false, errors };
  return {
    ok: true,
    value: {
      deployment_ids: deployments,
      confirm_billable: true,
      max_spend_usd: limit ?? "",
    },
  };
}
