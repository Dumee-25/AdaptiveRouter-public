/**
 * Runtime configuration for the web server.
 *
 * Read when a request is handled, from the environment of the running container
 * (never baked into the build), and never sent to the browser.
 */
import "server-only";

import type { ClientConfig } from "@/lib/api-client";

const DEFAULT_CONTROL_API_URL = "http://control-api:8081";
const DEFAULT_PUBLIC_GATEWAY_URL = "http://127.0.0.1:18080";

export function controlApiConfig(): ClientConfig {
  return {
    baseUrl: process.env.CONTROL_API_INTERNAL_URL || DEFAULT_CONTROL_API_URL,
  };
}

/** Where applications reach the gateway, shown in the quickstart. Display only. */
export function publicGatewayUrl(): string {
  return (
    process.env.PUBLIC_GATEWAY_BASE_URL || DEFAULT_PUBLIC_GATEWAY_URL
  ).replace(/\/+$/, "");
}

/**
 * Whether cookies carry the `Secure` attribute. On everywhere but development,
 * where the stack is reached over plain HTTP on localhost. `TENAX_COOKIE_SECURE`
 * overrides either way.
 */
export function cookiesSecure(): boolean {
  const explicit = process.env.TENAX_COOKIE_SECURE;
  if (explicit !== undefined && explicit !== "") {
    return ["1", "true", "yes"].includes(explicit.toLowerCase());
  }
  return process.env.APP_ENV !== "development";
}

/** How long a remembered organization or project choice lasts. */
export const PREFERENCE_MAX_AGE_SECONDS = 60 * 60 * 24 * 365;
