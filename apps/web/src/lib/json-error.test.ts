import { describe, expect, it } from "vitest";

import { describeJsonError } from "@/lib/json-error";

function parseError(text: string): unknown {
  try {
    JSON.parse(text);
  } catch (error) {
    return error;
  }
  throw new Error("expected a parse error");
}

describe("describeJsonError", () => {
  it("names a line and column when the parser gives them", () => {
    const text = describeJsonError(
      new SyntaxError("Expected ',' in JSON at position 12 (line 3 column 5)"),
    );

    expect(text).toBe("That is not valid JSON (line 3, column 5).");
  });

  it("falls back to the character position", () => {
    expect(
      describeJsonError(
        new SyntaxError("Unexpected token } in JSON at position 40"),
      ),
    ).toBe("That is not valid JSON (near character 40).");
  });

  it("says nothing more than that when there is no position", () => {
    expect(describeJsonError(new SyntaxError("whatever"))).toBe(
      "That is not valid JSON.",
    );
    expect(describeJsonError("not an error")).toBe("That is not valid JSON.");
  });

  it("never repeats the text that failed to parse", () => {
    const secret = "sk-live-SENTINEL-0123456789";

    for (const source of [
      secret,
      `{"key": ${secret}}`,
      `[1, 2, ${secret}`,
      `"unterminated ${secret}`,
    ]) {
      const text = describeJsonError(parseError(source));

      expect(text).not.toContain("SENTINEL");
      expect(text.startsWith("That is not valid JSON")).toBe(true);
    }
  });
});
