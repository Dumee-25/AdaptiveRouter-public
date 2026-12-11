/**
 * How a status looks: always text and a symbol, never colour alone.
 *
 * `tone` only picks the colour. The symbol and the words carry the meaning, so
 * the status is as readable in monochrome, to a screen reader, or to someone who
 * cannot tell the colours apart.
 */
export type Tone = "ok" | "warn" | "bad" | "neutral";

export interface Presentation {
  tone: Tone;
  symbol: string;
  text: string;
}

const PROVIDER: Record<string, Presentation> = {
  active: { tone: "ok", symbol: "✓", text: "Verified" },
  pending: { tone: "warn", symbol: "…", text: "Not verified yet" },
  failed: { tone: "bad", symbol: "×", text: "Verification failed" },
  disabled: { tone: "neutral", symbol: "–", text: "Disabled" },
};

export function providerStatus(status: string): Presentation {
  return PROVIDER[status] ?? { tone: "neutral", symbol: "?", text: status };
}

const KEY: Record<string, Presentation> = {
  active: { tone: "ok", symbol: "✓", text: "Active" },
  expired: { tone: "warn", symbol: "!", text: "Expired" },
  revoked: { tone: "bad", symbol: "×", text: "Revoked" },
};

export function keyStatus(status: string): Presentation {
  return KEY[status] ?? { tone: "neutral", symbol: "?", text: status };
}

/** A deployment is routable when it is enabled and its provider account is verified. */
export function deploymentStatus(
  enabled: boolean,
  providerState: string,
): Presentation {
  if (!enabled) return { tone: "neutral", symbol: "–", text: "Disabled" };
  if (providerState === "active")
    return { tone: "ok", symbol: "✓", text: "Routable" };
  if (providerState === "disabled") {
    return { tone: "neutral", symbol: "–", text: "Provider disabled" };
  }
  return { tone: "warn", symbol: "!", text: "Provider not verified" };
}

export function healthStatus(
  health: { status: "ok" | "failed" } | null,
): Presentation {
  if (health === null)
    return { tone: "neutral", symbol: "?", text: "Not checked" };
  return health.status === "ok"
    ? { tone: "ok", symbol: "✓", text: "Healthy" }
    : { tone: "bad", symbol: "×", text: "Check failed" };
}

/** Where a budget's current period stands. A soft budget is reported, never enforced. */
export function budgetStatus(
  mode: string,
  current: { exhausted: boolean; alert_reached: boolean },
): Presentation {
  if (current.exhausted) {
    return mode === "hard"
      ? { tone: "bad", symbol: "×", text: "Exhausted: requests are refused" }
      : { tone: "warn", symbol: "!", text: "Over the limit (not enforced)" };
  }
  if (current.alert_reached) {
    return { tone: "warn", symbol: "!", text: "Alert threshold reached" };
  }
  return { tone: "ok", symbol: "✓", text: "Within budget" };
}

/** Why a verification failed, in words (the codes are the gateway's fixed vocabulary). */
const FAILURES: Record<string, string> = {
  UPSTREAM_REJECTED_CREDENTIAL: "The provider rejected the credential.",
  UPSTREAM_UNREACHABLE: "The provider could not be reached.",
  UPSTREAM_TIMEOUT: "The provider did not answer in time.",
  UPSTREAM_UNAVAILABLE: "The provider answered with an error.",
  UPSTREAM_REJECTED: "The provider refused the check.",
  UPSTREAM_PROBE_UNSUPPORTED:
    "The provider has no model listing to check against.",
  ENDPOINT_NOT_ALLOWED:
    "The gateway's operator has not approved this endpoint.",
  CREDENTIAL_UNREADABLE:
    "The stored credential could not be read. Enter it again.",
  ACCOUNT_NOT_FOUND: "The gateway could not find this account.",
  UNSUPPORTED_PROVIDER_TYPE:
    "The gateway has no adapter for this provider type.",
};

export function describeFailure(code: string | null | undefined): string {
  if (!code) return "The check failed.";
  return FAILURES[code] ?? "The check failed.";
}
