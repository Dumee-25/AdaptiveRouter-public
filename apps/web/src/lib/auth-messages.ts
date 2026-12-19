/**
 * What the sign-in and sign-up pages say when something goes wrong.
 *
 * The route handlers send the person back with a short reason code in the URL
 * (never the e-mail or anything typed), and the page turns it into words here.
 * An unknown code gets the generic message, so a link cannot make the page say
 * something of an attacker's choosing.
 */
const SIGN_IN: Record<string, string> = {
  invalid: "Invalid e-mail or password.",
  locked:
    "Too many failed attempts, for this account or from your network. Try again later.",
  unavailable: "Tenax could not reach its control API. Try again in a moment.",
  origin:
    "That request did not come from this site. Reload the page and try again.",
  failed: "Sign-in did not work. Try again.",
};

const SIGN_UP: Record<string, string> = {
  exists: "An account with that e-mail already exists. Sign in instead.",
  invalid:
    "That e-mail address or password was not accepted. Use a valid e-mail address and a longer password (12 characters or more unless your administrator set otherwise).",
  disabled:
    "Creating accounts is turned off here. Ask an administrator to add you.",
  locked: "Too many attempts. Try again later.",
  unavailable: "Tenax could not reach its control API. Try again in a moment.",
  origin:
    "That request did not come from this site. Reload the page and try again.",
  failed: "Creating the account did not work. Try again.",
};

export function signInMessage(reason: unknown): string | null {
  if (typeof reason !== "string" || reason === "") return null;
  return SIGN_IN[reason] ?? SIGN_IN.failed!;
}

export function signUpMessage(reason: unknown): string | null {
  if (typeof reason !== "string" || reason === "") return null;
  return SIGN_UP[reason] ?? SIGN_UP.failed!;
}

/** The reason code for an API error code, on the sign-in path. */
export function signInReason(code: string): string {
  switch (code) {
    case "UNAUTHORIZED":
      return "invalid";
    case "RATE_LIMITED":
      return "locked";
    case "UNAVAILABLE":
      return "unavailable";
    default:
      return "failed";
  }
}

/** The reason code for an API error code, on the sign-up path. */
export function signUpReason(code: string, status: number): string {
  if (code === "CONFLICT") return "exists";
  if (code === "FORBIDDEN" || status === 403) return "disabled";
  if (code === "INVALID_REQUEST") return "invalid";
  if (code === "RATE_LIMITED") return "locked";
  if (code === "UNAVAILABLE") return "unavailable";
  return "failed";
}
