/**
 * Where a JSON document went wrong, without repeating any of it.
 *
 * `JSON.parse` messages sometimes quote the start of the text they choked on, and
 * a pasted document is the person's own, but an error message should name a
 * place, not echo content. This keeps only the position the parser reported.
 */
export function describeJsonError(error: unknown): string {
  const message = error instanceof Error ? error.message : "";
  const located = /\(line (\d+) column (\d+)\)/.exec(message);
  if (located) {
    return `That is not valid JSON (line ${located[1]}, column ${located[2]}).`;
  }
  const position = /position (\d+)/.exec(message);
  if (position) {
    return `That is not valid JSON (near character ${position[1]}).`;
  }
  return "That is not valid JSON.";
}
