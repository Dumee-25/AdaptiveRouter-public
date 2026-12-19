"use server";

/** The signed-in person's own account. */
import { done, failure } from "@/lib/action-helpers";
import type { ActionState } from "@/lib/action-state";
import type { PasswordChangeOut } from "@/lib/control-api.types";
import { call, requireSession } from "@/lib/dal";
import { text } from "@/lib/form";

export async function changePassword(
  _previous: ActionState,
  formData: FormData,
): Promise<ActionState> {
  const session = await requireSession();
  const next = text(formData, "new_password");
  if (next !== text(formData, "confirm_password")) {
    return {
      status: "error",
      message: "The new password and its confirmation differ.",
    };
  }
  let result: PasswordChangeOut;
  try {
    result = await call<PasswordChangeOut>(session, "/api/v1/auth/password", {
      method: "POST",
      body: {
        current_password: text(formData, "current_password"),
        new_password: next,
      },
    });
  } catch (error) {
    return failure(error);
  }
  const others = result.other_sessions_revoked;
  return done(
    others === 0
      ? "Password changed."
      : `Password changed. ${others} other ${others === 1 ? "session was" : "sessions were"} signed out.`,
  );
}
