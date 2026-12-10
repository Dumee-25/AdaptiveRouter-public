import { describe, expect, it } from "vitest";

import {
  countChanges,
  diffLines,
  documentLines,
  MAX_DIFF_LINES,
} from "@/lib/diff";
import { freshPolicyName, policyTemplate } from "@/lib/policy-template";

describe("diffLines", () => {
  it("marks nothing for identical text", () => {
    const lines = diffLines(["a", "b"], ["a", "b"]);

    expect(lines).toEqual([
      { kind: "same", text: "a" },
      { kind: "same", text: "b" },
    ]);
  });

  it("finds an inserted, a removed and a changed line", () => {
    const lines = diffLines(["a", "b", "c", "d"], ["a", "c", "x", "d", "e"]);

    expect(lines).toEqual([
      { kind: "same", text: "a" },
      { kind: "del", text: "b" },
      { kind: "same", text: "c" },
      { kind: "add", text: "x" },
      { kind: "same", text: "d" },
      { kind: "add", text: "e" },
    ]);
    expect(countChanges(lines!)).toEqual({ added: 2, removed: 1 });
  });

  it("handles one side being empty", () => {
    expect(diffLines([], ["a"])).toEqual([{ kind: "add", text: "a" }]);
    expect(diffLines(["a"], [])).toEqual([{ kind: "del", text: "a" }]);
    expect(diffLines([], [])).toEqual([]);
  });

  it("reconstructs both sides exactly", () => {
    const before = ["{", '  "a": 1,', '  "b": 2', "}"];
    const after = ["{", '  "a": 1,', '  "b": 3,', '  "c": 4', "}"];

    const lines = diffLines(before, after)!;

    expect(lines.filter((l) => l.kind !== "add").map((l) => l.text)).toEqual(
      before,
    );
    expect(lines.filter((l) => l.kind !== "del").map((l) => l.text)).toEqual(
      after,
    );
  });

  it("declines a pair too large to compare cheaply", () => {
    const big = Array.from({ length: MAX_DIFF_LINES + 1 }, (_, n) => String(n));

    expect(diffLines(big, ["x"])).toBeNull();
  });
});

describe("documentLines", () => {
  it("is the same whatever order the keys were written in", () => {
    expect(documentLines({ b: 1, a: { d: 1, c: 2 } })).toEqual(
      documentLines({ a: { c: 2, d: 1 }, b: 1 }),
    );
  });

  it("indents by two and keeps array order", () => {
    expect(documentLines({ a: [3, 1, 2] })).toEqual([
      "{",
      '  "a": [',
      "    3,",
      "    1,",
      "    2",
      "  ]",
      "}",
    ]);
  });
});

describe("policyTemplate", () => {
  it("routes by priority among exactly the aliases given", () => {
    const template = policyTemplate("my-policy", ["fast", "cheap"]) as {
      name: string;
      routing: {
        strategy: string;
        allowed_model_aliases: string[];
        priority_order: string[];
      };
      constraints: { unknown_price_behavior: string };
    };

    expect(template.name).toBe("my-policy");
    expect(template.routing.strategy).toBe("priority");
    expect(template.routing.allowed_model_aliases).toEqual(["fast", "cheap"]);
    expect(template.routing.priority_order).toEqual(["fast", "cheap"]);
    expect(template.constraints.unknown_price_behavior).toBe("reject");
  });

  it("does not share its alias lists with the caller", () => {
    const aliases = ["a"];
    const template = policyTemplate("p", aliases) as {
      routing: { priority_order: string[] };
    };

    template.routing.priority_order.push("b");

    expect(aliases).toEqual(["a"]);
  });
});

describe("freshPolicyName", () => {
  it("uses the first name not taken", () => {
    expect(freshPolicyName([])).toBe("my-policy");
    expect(freshPolicyName(["my-policy"])).toBe("my-policy-2");
    expect(freshPolicyName(["my-policy", "my-policy-2", "other"])).toBe(
      "my-policy-3",
    );
  });
});
