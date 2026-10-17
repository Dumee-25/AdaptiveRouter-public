/**
 * Shared plumbing for Server Actions.
 *
 * Every action re-establishes who is calling from the session (see `dal.ts`)
 * and sends the control API only identifiers and the fields of the form; the
 * API is what decides whether the person may do it. These helpers turn its
 * answers into what the form shows.
 */
import "server-only";

import type { ActionState, Reveal } from "@/lib/action-state";
import { ApiError } from "@/lib/api-client";

/**
 * An `ApiError` as the form's error message. Anything else is not ours to
 * swallow, and is thrown again: that includes the exceptions Next uses for
 * `redirect()` and `notFound()`.
 */
export function failure(error: unknown): ActionState {
  if (error instanceof ApiError) {
    return {
      status: "error",
      message:
        error.status === 0
          ? "The control API is not reachable. Try again in a moment."
          : error.message,
    };
  }
  throw error;
}

export function done(
  message: string,
  reveal?: Reveal,
  details?: string[],
): ActionState {
  return {
    status: "done",
    message,
    ...(details && details.length > 0 ? { details } : {}),
    ...(reveal ? { reveal } : {}),
  };
}
