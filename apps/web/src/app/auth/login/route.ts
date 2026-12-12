import { refuseCrossSite, seeOther, signIn } from "@/lib/auth-flow";
import { signInReason } from "@/lib/auth-messages";
import { clientAddressHeader } from "@/lib/client-address";
import { isSameOrigin } from "@/lib/origin";
import { safeNextPath } from "@/lib/safe-redirect";

/** Sign-in from the login page's plain HTML form. Needs no script in the browser. */
export async function POST(request: Request) {
  if (!isSameOrigin(request.headers)) return refuseCrossSite();

  const form = await request.formData();
  const email = String(form.get("email") ?? "").trim();
  const password = String(form.get("password") ?? "");
  const next = safeNextPath(form.get("next"));

  const back = (reason: string) =>
    seeOther(`/login?error=${reason}&next=${encodeURIComponent(next)}`);

  if (email === "" || password === "") return back("invalid");
  const result = await signIn(
    email,
    password,
    clientAddressHeader(request.headers),
  );
  if (!result.ok) return back(signInReason(result.error.code));
  return seeOther(next, result.cookie);
}
