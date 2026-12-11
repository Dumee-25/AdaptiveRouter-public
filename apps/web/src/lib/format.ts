/**
 * Small, deterministic formatters for the console.
 *
 * Everything is UTC and locale-independent, so the server and the browser agree
 * on the text (no hydration mismatch) and a screenshot or a pasted log line means
 * the same thing to everyone.
 */

const DASH = "—";

/** `2026-10-13 09:05 UTC`, or a dash for no value. */
export function formatTimestamp(iso: string | null | undefined): string {
  if (!iso) return DASH;
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return DASH;
  return `${moment.toISOString().slice(0, 16).replace("T", " ")} UTC`;
}

const UNITS: ReadonlyArray<readonly [number, string]> = [
  [86_400, "day"],
  [3_600, "hour"],
  [60, "minute"],
];

/** `5 minutes ago`, `in 2 hours`, `just now`; a dash for no value. */
export function formatRelative(
  iso: string | null | undefined,
  now: Date,
): string {
  if (!iso) return DASH;
  const moment = new Date(iso);
  if (Number.isNaN(moment.getTime())) return DASH;

  const seconds = Math.round((moment.getTime() - now.getTime()) / 1000);
  const magnitude = Math.abs(seconds);
  if (magnitude < 45) return "just now";
  for (const [size, unit] of UNITS) {
    if (magnitude >= size * 0.75 || unit === "minute") {
      const count = Math.max(1, Math.round(magnitude / size));
      const text = `${count} ${unit}${count === 1 ? "" : "s"}`;
      return seconds < 0 ? `${text} ago` : `in ${text}`;
    }
  }
  return DASH;
}

export function plural(
  count: number,
  singular: string,
  many = `${singular}s`,
): string {
  return `${count} ${count === 1 ? singular : many}`;
}

/** The start of an identifier, enough to recognise it in a list. */
export function shortId(id: string): string {
  return id.slice(0, 8);
}

/**
 * A price per million tokens as the API stores it (a decimal string), without
 * trailing zeros, e.g. `0.150000` becomes `$0.15`.
 */
export function formatPrice(
  value: string | null | undefined,
  currency = "USD",
): string {
  if (value === null || value === undefined || value === "") return DASH;
  const trimmed = value.includes(".")
    ? value.replace(/0+$/, "").replace(/\.$/, "")
    : value;
  const symbol = currency === "USD" ? "$" : "";
  return `${symbol}${trimmed}${symbol ? "" : ` ${currency}`}`;
}

/**
 * A US dollar amount as the API sends it (a decimal string), with at least two
 * decimals and every further digit kept: `12.5` is `$12.50`, `0.000123` stays
 * `$0.000123`. Small amounts are real spend and are never rounded away.
 */
export function formatUsd(value: string | null | undefined): string {
  if (value === null || value === undefined || value === "") return DASH;
  if (!/^\d+(\.\d+)?$/.test(value)) return value;
  const [whole, fraction = ""] = value.split(".");
  const digits = fraction.replace(/0+$/, "").padEnd(2, "0");
  return `$${whole}.${digits}`;
}

/** Milliseconds as `250 ms` or `1.5 s`. */
export function formatDuration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return DASH;
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const seconds = ms / 1000;
  return `${Number.isInteger(seconds) ? seconds : seconds.toFixed(1)} s`;
}
