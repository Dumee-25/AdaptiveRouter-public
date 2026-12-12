/**
 * The browser's address, as this server was told it, for the control API's
 * per-address sign-in limits (ADR 0036).
 *
 * The control API only ever sees this server, so the address is relayed in
 * `x-tenax-client-ip`. It is the last entry of `X-Forwarded-For`: the one added by
 * the closest proxy (the TLS proxy in staging and production, which replaces what
 * a client sent), or by Next.js itself from the connection when there is no proxy
 * and the header is absent. Without a proxy in front a client can choose it, so
 * the per-address limit is only as good as the proxy; the per-account lock does not
 * depend on it. Never used for anything but rate limiting.
 */
import "server-only";

export const CLIENT_IP_HEADER = "x-tenax-client-ip";

const MAX_LENGTH = 64; // an IPv6 address with a zone is shorter than this

export function clientAddress(headers: Headers): string | null {
  const forwarded = headers.get("x-forwarded-for");
  if (forwarded === null) return null;
  const last = forwarded.split(",").at(-1)?.trim() ?? "";
  if (last === "" || last.length > MAX_LENGTH) return null;
  // Addresses only: digits, hex, dots and colons (and a bracketed form's brackets).
  if (!/^[0-9A-Fa-f:.[\]]+$/.test(last)) return null;
  return last.replace(/^\[|\]$/g, "");
}

/** The header to send, or none. */
export function clientAddressHeader(headers: Headers): Record<string, string> {
  const address = clientAddress(headers);
  return address === null ? {} : { [CLIENT_IP_HEADER]: address };
}
