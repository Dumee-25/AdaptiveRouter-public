/**
 * The API styles the gateway has an adapter for, as the control API accepts them.
 *
 * One list for the form, the action that reads it and the pages that show it, so
 * an option offered is always one the API takes.
 */
import type { ProviderCreate } from "@/lib/control-api.types";

export type ProviderType = NonNullable<ProviderCreate["provider_type"]>;

export const PROVIDER_TYPES = [
  ["openai_compatible", "OpenAI-compatible (Chat Completions)"],
  ["anthropic", "Anthropic (Messages API)"],
] as const satisfies ReadonlyArray<readonly [ProviderType, string]>;

export function isProviderType(value: string): value is ProviderType {
  return PROVIDER_TYPES.some(([type]) => type === value);
}

export function providerTypeLabel(value: string): string {
  return PROVIDER_TYPES.find(([type]) => type === value)?.[1] ?? value;
}
