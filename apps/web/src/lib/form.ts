/**
 * Reading what a form sent.
 *
 * `FormData` values are untrusted strings (or files). These helpers turn them
 * into the plain values the API expects and say nothing about validity beyond
 * the shape: the control API validates every field and its messages are what the
 * person sees.
 */
export function text(form: FormData, name: string): string {
  const value = form.get(name);
  return typeof value === "string" ? value.trim() : "";
}

/** The value as typed, without trimming (for secrets, where spaces may matter). */
export function raw(form: FormData, name: string): string {
  const value = form.get(name);
  return typeof value === "string" ? value : "";
}

/** `null` for an empty field, so "cleared" is expressible. */
export function optionalText(form: FormData, name: string): string | null {
  const value = text(form, name);
  return value === "" ? null : value;
}

/** An integer, `null` if empty, `NaN` if present but not a whole number (the API will say so). */
export function optionalInt(form: FormData, name: string): number | null {
  const value = text(form, name);
  if (value === "") return null;
  return /^-?\d+$/.test(value) ? Number(value) : Number.NaN;
}

/** A number, `null` if empty, `NaN` if present but not numeric. */
export function optionalNumber(form: FormData, name: string): number | null {
  const value = text(form, name);
  if (value === "") return null;
  return /^-?\d+(\.\d+)?$/.test(value) ? Number(value) : Number.NaN;
}

/** A checkbox: present when ticked. */
export function checked(form: FormData, name: string): boolean {
  return form.get(name) !== null;
}

/**
 * A decimal money amount kept as text, so no precision is lost on the way to
 * the API. `null` if empty; the original text if it is not a plain decimal (the
 * API rejects it with a message).
 */
export function optionalDecimal(form: FormData, name: string): string | null {
  const value = text(form, name);
  return value === "" ? null : value;
}
