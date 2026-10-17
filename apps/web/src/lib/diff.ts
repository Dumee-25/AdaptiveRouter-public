/**
 * A line diff, for comparing two published versions of a policy.
 *
 * Versions are immutable, so "what changed between v2 and v3" has one answer; this
 * computes it from the longest common subsequence of their lines. Documents are
 * a few dozen lines, so the quadratic table is fine; past a generous limit it
 * declines rather than freezing a request.
 */
export type DiffKind = "same" | "add" | "del";

export interface DiffLine {
  kind: DiffKind;
  text: string;
}

export const MAX_DIFF_LINES = 2000;

export function diffLines(
  before: string[],
  after: string[],
): DiffLine[] | null {
  if (before.length > MAX_DIFF_LINES || after.length > MAX_DIFF_LINES)
    return null;

  const rows = before.length;
  const cols = after.length;
  // lengths[i][j]: the longest common subsequence of before[i..] and after[j..].
  const lengths: number[][] = Array.from({ length: rows + 1 }, () =>
    new Array<number>(cols + 1).fill(0),
  );
  for (let i = rows - 1; i >= 0; i -= 1) {
    for (let j = cols - 1; j >= 0; j -= 1) {
      lengths[i]![j] =
        before[i] === after[j]
          ? lengths[i + 1]![j + 1]! + 1
          : Math.max(lengths[i + 1]![j]!, lengths[i]![j + 1]!);
    }
  }

  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < rows && j < cols) {
    if (before[i] === after[j]) {
      out.push({ kind: "same", text: before[i]! });
      i += 1;
      j += 1;
    } else if (lengths[i + 1]![j]! >= lengths[i]![j + 1]!) {
      out.push({ kind: "del", text: before[i]! });
      i += 1;
    } else {
      out.push({ kind: "add", text: after[j]! });
      j += 1;
    }
  }
  while (i < rows) out.push({ kind: "del", text: before[i++]! });
  while (j < cols) out.push({ kind: "add", text: after[j++]! });
  return out;
}

/** A JSON document as the lines a person reads, with keys in a stable order. */
export function documentLines(document: unknown): string[] {
  return JSON.stringify(sortKeys(document), null, 2).split("\n");
}

function sortKeys(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(sortKeys);
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>)
        .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
        .map(([key, inner]) => [key, sortKeys(inner)]),
    );
  }
  return value;
}

export function countChanges(lines: DiffLine[]): {
  added: number;
  removed: number;
} {
  return {
    added: lines.filter((line) => line.kind === "add").length,
    removed: lines.filter((line) => line.kind === "del").length,
  };
}
