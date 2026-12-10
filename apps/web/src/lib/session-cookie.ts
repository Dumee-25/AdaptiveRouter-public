/**
 * Reading the session cookie out of the control API's sign-in response.
 *
 * The web server signs people in on their behalf and then holds the control
 * API's session token in its own `HttpOnly` cookie. The token is the API's
 * business: this only lifts it out of `Set-Cookie`, with its lifetime.
 */

export interface SessionCookie {
  value: string;
  /** Seconds the API says it lives, if it said. */
  maxAgeSeconds: number | null;
}

export function extractSessionCookie(
  setCookieHeaders: readonly string[],
  name: string,
): SessionCookie | null {
  for (const header of setCookieHeaders) {
    const [pair = "", ...attributes] = header
      .split(";")
      .map((part) => part.trim());
    const separator = pair.indexOf("=");
    if (separator <= 0 || pair.slice(0, separator) !== name) continue;
    const value = pair.slice(separator + 1);
    if (value === "") continue; // a deletion, not a session

    let maxAgeSeconds: number | null = null;
    for (const attribute of attributes) {
      const [key = "", raw = ""] = attribute.split("=");
      if (key.toLowerCase() === "max-age" && /^\d+$/.test(raw)) {
        maxAgeSeconds = Number(raw);
      }
    }
    return { value, maxAgeSeconds };
  }
  return null;
}
