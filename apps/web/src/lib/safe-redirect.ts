/**
 * Where to send someone after signing in, without letting a link choose a
 * destination outside this application.
 *
 * Only a path inside the console is accepted: it must start with `/console`
 * (followed by nothing, `/`, `?` or `#`) and contain no scheme, host, backslash,
 * control character, `//` or `..` segment. Anything else is the fallback.
 */
export const DEFAULT_DESTINATION = "/console";

export function safeNextPath(
  value: unknown,
  fallback: string = DEFAULT_DESTINATION,
): string {
  if (typeof value !== "string" || value.length === 0 || value.length > 512)
    return fallback;
  if (!/^\/console(?:[/?#]|$)/.test(value)) return fallback;
  if (/[\u0000-\u001f\u007f\\]/.test(value) || value.includes("//"))
    return fallback;
  // A path that climbs out of the console is not "inside the console", however it is spelled.
  if (/(^|[/?#])\.\.?($|[/?#])/.test(value)) return fallback;
  return value;
}
