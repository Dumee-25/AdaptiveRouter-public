/**
 * Is this request from a page of this site?
 *
 * Server Actions have the framework's own check. The few route handlers that
 * take a form post (sign-in, sign-up) do this one: the `Origin` header must name
 * the host the request was sent to. A request with no `Origin` is accepted only
 * if the browser says it is same-origin (`Sec-Fetch-Site`); otherwise it is
 * refused, so a forged cross-site form post cannot sign someone in as someone
 * else or probe for accounts.
 */
export function isSameOrigin(headers: Headers): boolean {
  const host = headers.get("x-forwarded-host") ?? headers.get("host");
  if (!host) return false;

  const origin = headers.get("origin");
  if (origin !== null) {
    try {
      return new URL(origin).host.toLowerCase() === host.toLowerCase();
    } catch {
      return false;
    }
  }
  const site = headers.get("sec-fetch-site");
  return site === "same-origin" || site === "none";
}
