/**
 * A small client for the control API, used only from the web server.
 *
 * The browser never calls the control API: pages and Server Actions run here, on
 * the server, and talk to it over the internal network with the person's session.
 * Nothing in this file touches cookies or environment variables (the callers
 * pass what is needed), so it can be tested with a fake `fetch`.
 *
 * Errors are the API's own envelope, kept as `ApiError`. Their messages name
 * fields and constraints, never the values sent, so they are safe to show.
 */
import type { ErrorResponse } from "./control-api.types";

export type FetchLike = (
  input: string,
  init?: RequestInit,
) => Promise<Response>;

export const SESSION_COOKIE = "tenax_session";
export const CSRF_HEADER = "x-csrf-token";
export const DEFAULT_TIMEOUT_MS = 10_000;

export class ApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly requestId: string | null;
  readonly retryable: boolean;

  constructor(
    status: number,
    code: string,
    message: string,
    requestId: string | null = null,
    retryable = false,
  ) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.requestId = requestId;
    this.retryable = retryable;
  }
}

export interface ClientConfig {
  baseUrl: string;
  fetchImpl?: FetchLike;
  timeoutMs?: number;
}

/** What identifies the signed-in person to the API. */
export interface Auth {
  token: string;
  /** Required for anything that changes data (the API checks it). */
  csrf?: string;
}

export type Query = Record<
  string,
  string | number | boolean | null | undefined
>;

export interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  auth?: Auth | null;
  query?: Query;
  /** Overrides the client's timeout for one slow call (a Lab playground call). */
  timeoutMs?: number;
  /** Extra headers (sign-in and sign-up relay the browser's address). */
  headers?: Record<string, string>;
}

function url(config: ClientConfig, path: string, query?: Query): string {
  const base = config.baseUrl.replace(/\/+$/, "");
  const search = new URLSearchParams();
  for (const [name, value] of Object.entries(query ?? {})) {
    if (value !== undefined && value !== null) search.set(name, String(value));
  }
  const text = search.toString();
  return `${base}${path}${text ? `?${text}` : ""}`;
}

const FALLBACK_MESSAGES: Record<number, string> = {
  400: "The request was not valid.",
  401: "You are not signed in.",
  403: "Your role does not permit this.",
  404: "Not found.",
  409: "That conflicts with the current state.",
  413: "That was too large to send.",
  429: "Too many requests. Try again shortly.",
};

/** The API's error envelope as an `ApiError`, or a generic one if the body is not an envelope. */
export function parseApiError(status: number, text: string): ApiError {
  try {
    const body = JSON.parse(text) as Partial<ErrorResponse> | null;
    const error = body?.error;
    if (
      error &&
      typeof error.code === "string" &&
      typeof error.message === "string"
    ) {
      return new ApiError(
        status,
        error.code,
        error.message,
        typeof error.request_id === "string" ? error.request_id : null,
        error.retryable === true,
      );
    }
  } catch {
    // not JSON: fall through
  }
  if (status >= 500) {
    return new ApiError(
      status,
      "INTERNAL_ERROR",
      "The control API had a problem.",
      null,
      true,
    );
  }
  return new ApiError(
    status,
    "INVALID_REQUEST",
    FALLBACK_MESSAGES[status] ?? "The request could not be processed.",
  );
}

/** One request, returning the raw response (used by sign-in, which needs the cookie header). */
export async function rawRequest(
  config: ClientConfig,
  path: string,
  options: RequestOptions = {},
): Promise<Response> {
  const method = options.method ?? "GET";
  const headers: Record<string, string> = {
    ...options.headers,
    accept: "application/json",
  };
  if (options.body !== undefined) headers["content-type"] = "application/json";
  if (options.auth) {
    headers.cookie = `${SESSION_COOKIE}=${options.auth.token}`;
    if (method !== "GET") {
      if (!options.auth.csrf)
        throw new Error("A change was attempted without a CSRF token.");
      headers[CSRF_HEADER] = options.auth.csrf;
    }
  }

  const fetchImpl: FetchLike =
    config.fetchImpl ?? ((input, init) => fetch(input, init));
  try {
    return await fetchImpl(url(config, path, options.query), {
      method,
      headers,
      body:
        options.body === undefined ? undefined : JSON.stringify(options.body),
      cache: "no-store",
      redirect: "manual",
      signal: AbortSignal.timeout(
        options.timeoutMs ?? config.timeoutMs ?? DEFAULT_TIMEOUT_MS,
      ),
    });
  } catch {
    throw new ApiError(
      0,
      "UNAVAILABLE",
      "The control API is not reachable.",
      null,
      true,
    );
  }
}

/** One request, parsed. Throws `ApiError` for any non-2xx answer. */
export async function request<T>(
  config: ClientConfig,
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const response = await rawRequest(config, path, options);
  const text = await response.text();
  if (!response.ok) throw parseApiError(response.status, text);
  if (response.status === 204 || text === "") return undefined as T;
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new ApiError(
      response.status,
      "INTERNAL_ERROR",
      "The control API sent an unreadable answer.",
    );
  }
}
