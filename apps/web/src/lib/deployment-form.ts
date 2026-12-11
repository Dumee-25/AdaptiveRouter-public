/**
 * The deployment form: from what was typed to what the control API takes.
 *
 * Pure functions, so every rule is tested without a browser or a server.
 *
 * Two traps this guards against. A field that is not a number must never become
 * `null` on its way to JSON (`JSON.stringify(NaN)` is `null`, which would quietly
 * clear a limit instead of refusing it), so malformed numbers are reported here,
 * before anything is sent. And an edit sends only what changed, so a new
 * capability version (which makes earlier quality results stale) and a new price
 * history entry happen only when the person really changed those things.
 */
import type {
  CapabilitiesBody,
  DeploymentCreate,
  DeploymentOut,
  DeploymentUpdate,
  LatencyPriorBody,
  RateCardBody,
  TimeoutsBody,
} from "@/lib/control-api.types";
import {
  checked,
  optionalDecimal,
  optionalInt,
  optionalNumber,
  optionalText,
  text,
} from "@/lib/form";

export const CAPABILITY_FIELDS = [
  ["chat", "Chat completions"],
  ["streaming", "Streaming responses"],
  ["stream_usage", "Token usage while streaming"],
  ["system_messages", "System messages"],
  ["developer_role", "Developer role"],
] as const satisfies ReadonlyArray<readonly [keyof CapabilitiesBody, string]>;

export interface DeploymentFields {
  name: string;
  providerId: string;
  modelId: string;
  region: string | null;
  regionVerified: boolean;
  capabilities: Required<CapabilitiesBody>;
  contextWindow: number | null;
  maxOutputTokens: number | null;
  /** Both prices, or null if neither was entered. */
  price: {
    input: string;
    output: string;
    source: "provider_list_price" | "admin_declared";
    verified: boolean;
  } | null;
  latency: { ttfbMs: number; msPerToken: string; verified: boolean } | null;
  reliability: number | null;
  timeouts: TimeoutsBody;
  /** Calls in flight at once across every gateway; null leaves the gateway's default. */
  maxConcurrency: number | null;
  /** The provider's request rate limit for this deployment, per minute; null if not known. */
  rateLimitRpm: number | null;
}

export type Parsed =
  { ok: true; fields: DeploymentFields } | { ok: false; errors: string[] };

export function readDeploymentForm(form: FormData): Parsed {
  const errors: string[] = [];

  const wholeNumber = (name: string, label: string): number | null => {
    const value = optionalInt(form, name);
    if (value !== null && !Number.isSafeInteger(value)) {
      errors.push(`${label} must be a whole number.`);
      return null;
    }
    return value;
  };
  const decimalNumber = (name: string, label: string): number | null => {
    const value = optionalNumber(form, name);
    if (value !== null && !Number.isFinite(value)) {
      errors.push(`${label} must be a number.`);
      return null;
    }
    return value;
  };

  const capabilities = Object.fromEntries(
    CAPABILITY_FIELDS.map(([key]) => [key, checked(form, `cap_${key}`)]),
  ) as Required<CapabilitiesBody>;

  const priceIn = optionalDecimal(form, "price_input");
  const priceOut = optionalDecimal(form, "price_output");
  let price: DeploymentFields["price"] = null;
  if (priceIn !== null || priceOut !== null) {
    if (priceIn === null || priceOut === null) {
      errors.push("Give both the input and the output price, or neither.");
    } else {
      price = {
        input: priceIn,
        output: priceOut,
        source:
          text(form, "price_source") === "provider_list_price"
            ? "provider_list_price"
            : "admin_declared",
        verified: checked(form, "price_verified"),
      };
    }
  }

  const ttfb = wholeNumber("latency_ttfb_ms", "Time to first byte");
  const perToken = optionalDecimal(form, "latency_ms_per_token");
  let latency: DeploymentFields["latency"] = null;
  if (ttfb !== null || perToken !== null) {
    if (ttfb === null || perToken === null) {
      errors.push(
        "Give both the time to first byte and the time per output token, or neither.",
      );
    } else {
      latency = {
        ttfbMs: ttfb,
        msPerToken: perToken,
        verified: checked(form, "latency_verified"),
      };
    }
  }

  const timeouts: TimeoutsBody = {
    connect_seconds: decimalNumber("timeout_connect", "The connect timeout"),
    first_byte_seconds: decimalNumber(
      "timeout_first_byte",
      "The first-byte timeout",
    ),
    stream_idle_seconds: decimalNumber(
      "timeout_stream_idle",
      "The stream idle timeout",
    ),
    request_deadline_seconds: decimalNumber(
      "timeout_deadline",
      "The request deadline",
    ),
  };

  const fields: DeploymentFields = {
    name: text(form, "name"),
    providerId: text(form, "provider_account_id"),
    modelId: text(form, "model_id"),
    region: optionalText(form, "region"),
    regionVerified: checked(form, "region_verified"),
    capabilities,
    contextWindow: wholeNumber("context_window", "The context window"),
    maxOutputTokens: wholeNumber("max_output_tokens", "The output limit"),
    price,
    latency,
    reliability: decimalNumber("reliability", "Reliability"),
    timeouts,
    maxConcurrency: wholeNumber("max_concurrency", "Concurrent calls"),
    rateLimitRpm: wholeNumber("rate_limit_rpm", "Requests per minute"),
  };

  return errors.length > 0 ? { ok: false, errors } : { ok: true, fields };
}

function rateCardBody(
  price: NonNullable<DeploymentFields["price"]>,
): RateCardBody {
  return {
    currency: "USD",
    input_per_million: price.input,
    output_per_million: price.output,
    source: price.source,
    verified: price.verified,
  };
}

function latencyBody(
  latency: NonNullable<DeploymentFields["latency"]>,
): LatencyPriorBody {
  return {
    ttfb_ms: latency.ttfbMs,
    ms_per_output_token: latency.msPerToken,
    source: "admin_declared",
    verified: latency.verified,
  };
}

export function createBody(
  organizationId: string,
  fields: DeploymentFields,
): DeploymentCreate {
  return {
    organization_id: organizationId,
    provider_account_id: fields.providerId,
    name: fields.name,
    model_id: fields.modelId,
    region: fields.region,
    region_verified: fields.regionVerified,
    capabilities: fields.capabilities,
    context_window: fields.contextWindow,
    max_output_tokens: fields.maxOutputTokens,
    rate_card: fields.price ? rateCardBody(fields.price) : null,
    latency_prior: fields.latency ? latencyBody(fields.latency) : null,
    reliability_prior: fields.reliability,
    timeouts: fields.timeouts,
    max_concurrency: fields.maxConcurrency,
    rate_limit_rpm: fields.rateLimitRpm,
  };
}

/** Two decimals that are the same number however they were written ("0.15" and "0.150000"). */
function sameDecimal(a: string, b: string): boolean {
  const x = Number(a);
  const y = Number(b);
  return Number.isFinite(x) && Number.isFinite(y) && x === y;
}

function sameCapabilities(
  a: Record<string, boolean>,
  b: Required<CapabilitiesBody>,
): boolean {
  return CAPABILITY_FIELDS.every(([key]) => (a[key] ?? false) === b[key]);
}

/**
 * The PATCH body for an edit: only what differs from the deployment as it is.
 * An empty object means nothing changed.
 */
export function updateBody(
  current: DeploymentOut,
  fields: DeploymentFields,
): DeploymentUpdate {
  const body: DeploymentUpdate = {};

  if (fields.modelId !== "" && fields.modelId !== current.model_id) {
    body.model_id = fields.modelId;
  }
  if (!sameCapabilities(current.capabilities, fields.capabilities)) {
    body.capabilities = fields.capabilities;
  }
  if (fields.contextWindow !== current.context_window) {
    body.context_window = fields.contextWindow;
  }
  if (fields.maxOutputTokens !== current.max_output_tokens) {
    body.max_output_tokens = fields.maxOutputTokens;
  }
  if (fields.region !== current.region) body.region = fields.region;
  if (fields.regionVerified !== current.region_verified) {
    body.region_verified = fields.regionVerified;
  }
  if (fields.reliability !== current.reliability_prior) {
    body.reliability_prior = fields.reliability;
  }
  // Capacity is operational: changing it never starts a new capability version.
  if (fields.maxConcurrency !== (current.max_concurrency ?? null)) {
    body.max_concurrency = fields.maxConcurrency;
  }
  if (fields.rateLimitRpm !== (current.rate_limit_rpm ?? null)) {
    body.rate_limit_rpm = fields.rateLimitRpm;
  }

  const oldLatency = current.latency_prior;
  const latencyChanged =
    fields.latency === null
      ? oldLatency !== null
      : oldLatency === null ||
        oldLatency.ttfb_ms !== fields.latency.ttfbMs ||
        !sameDecimal(
          String(oldLatency.ms_per_output_token),
          fields.latency.msPerToken,
        ) ||
        Boolean(oldLatency.verified) !== fields.latency.verified;
  if (latencyChanged) {
    body.latency_prior = fields.latency ? latencyBody(fields.latency) : null;
  }

  const t = current.timeouts;
  if (
    (t.connect_seconds ?? null) !== (fields.timeouts.connect_seconds ?? null) ||
    (t.first_byte_seconds ?? null) !==
      (fields.timeouts.first_byte_seconds ?? null) ||
    (t.stream_idle_seconds ?? null) !==
      (fields.timeouts.stream_idle_seconds ?? null) ||
    (t.request_deadline_seconds ?? null) !==
      (fields.timeouts.request_deadline_seconds ?? null)
  ) {
    body.timeouts = fields.timeouts;
  }

  // A price is added only when it differs: each change is a new entry in the price history,
  // and a blank price leaves the current one in place (the history is never erased).
  const rate = current.rate_card;
  if (
    fields.price !== null &&
    (rate === null ||
      !sameDecimal(rate.input_per_million, fields.price.input) ||
      !sameDecimal(rate.output_per_million, fields.price.output) ||
      rate.source !== fields.price.source ||
      rate.verified !== fields.price.verified)
  ) {
    body.rate_card = rateCardBody(fields.price);
  }

  return body;
}
