import { ApiError, rawRequest, parseApiError } from "@/lib/api-client";
import { refuseCrossSite, seeOther, signIn } from "@/lib/auth-flow";
import { signUpReason } from "@/lib/auth-messages";
import { clientAddressHeader } from "@/lib/client-address";
import { controlApiConfig } from "@/lib/config";
import { isSameOrigin } from "@/lib/origin";

/** Create an account from the sign-up page's plain HTML form, then sign it in. */
export async function POST(request: Request) {
  if (!isSameOrigin(request.headers)) return refuseCrossSite();

  const form = await request.formData();
  const email = String(form.get("email") ?? "").trim();
  const password = String(form.get("password") ?? "");
  const name = String(form.get("display_name") ?? "").trim();

  const back = (reason: string) => seeOther(`/signup?error=${reason}`);
  if (email === "" || password === "") return back("invalid");

  const relayed = clientAddressHeader(request.headers);
  let created: Response;
  try {
    created = await rawRequest(controlApiConfig(), "/api/v1/auth/signup", {
      method: "POST",
      body: { email, password, display_name: name === "" ? null : name },
      headers: relayed,
    });
  } catch (error) {
    if (error instanceof ApiError)
      return back(signUpReason(error.code, error.status));
    throw error;
  }
  if (!created.ok) {
    const error = parseApiError(created.status, await created.text());
    return back(signUpReason(error.code, error.status));
  }

  const result = await signIn(email, password, relayed);
  // The account exists; if signing in then fails, the person can do it by hand.
  if (!result.ok) return seeOther("/login");
  return seeOther("/console", result.cookie);
}
