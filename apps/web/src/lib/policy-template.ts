/**
 * A starting document for a new routing policy.
 *
 * It is built from the project's own aliases, so it validates as it stands, and
 * it asks for nothing exotic: route by priority among the aliases, with the
 * unknown-price rule left on its safe setting. It is a template, not a
 * recommendation about what a good policy is: edit it to say what you mean.
 */
export function policyTemplate(
  name: string,
  aliases: readonly string[],
): Record<string, unknown> {
  return {
    schema_version: 1,
    name,
    routing: {
      strategy: "priority",
      allowed_model_aliases: [...aliases],
      priority_order: [...aliases],
      output_token_estimate: {
        source: "rolling_average",
        min_samples: 5,
        default_output_tokens: 150,
        max_output_tokens_bound: 1024,
      },
    },
    constraints: {
      max_estimated_request_cost_usd: "1.00",
      deadline_ms: 25000,
      unknown_price_behavior: "reject",
      quality_gates: [],
    },
    reliability: {
      max_total_attempts: 1,
      retry_transient_statuses: [],
      fallback_before_first_byte: false,
      fallback_after_first_byte: false,
      timeout_connect_ms: 3000,
      timeout_first_byte_ms: 12000,
    },
  };
}

/** The name a template gets: unused, and valid as a policy name. */
export function freshPolicyName(existing: readonly string[]): string {
  const taken = new Set(existing);
  if (!taken.has("my-policy")) return "my-policy";
  for (let n = 2; n < 1000; n += 1) {
    if (!taken.has(`my-policy-${n}`)) return `my-policy-${n}`;
  }
  return "my-policy-new";
}
