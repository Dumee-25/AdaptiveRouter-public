import { describe, expect, it } from "vitest";

import { readAliasForm } from "@/lib/alias-form";

function form(values: Record<string, string>): FormData {
  const data = new FormData();
  for (const [name, value] of Object.entries(values)) data.set(name, value);
  return data;
}

describe("readAliasForm", () => {
  it("turns the list order into priorities", () => {
    const result = readAliasForm(
      form({
        alias: "support",
        target_0: "dep-a",
        target_1: "",
        target_2: "dep-b",
      }),
    );

    expect(result).toEqual({
      ok: true,
      alias: "support",
      body: {
        status: "active",
        deployments: [
          { deployment_id: "dep-a", priority: 0 },
          { deployment_id: "dep-b", priority: 1 },
        ],
      },
    });
  });

  it("keeps a disabled status, and treats anything else as active", () => {
    const disabled = readAliasForm(
      form({ alias: "a", target_0: "d", status: "disabled" }),
    );
    const odd = readAliasForm(
      form({ alias: "a", target_0: "d", status: "paused" }),
    );

    expect(disabled.ok && disabled.body.status).toBe("disabled");
    expect(odd.ok && odd.body.status).toBe("active");
  });

  it.each([
    "Support",
    "-support",
    "with space",
    "",
    "a".repeat(64),
    "emoji-😀",
    "a/b",
  ])("refuses the alias %j", (alias) => {
    const result = readAliasForm(form({ alias, target_0: "dep" }));

    expect(result.ok).toBe(false);
  });

  it("accepts the characters the gateway accepts", () => {
    expect(readAliasForm(form({ alias: "a.b_c-1", target_0: "dep" })).ok).toBe(
      true,
    );
    expect(readAliasForm(form({ alias: "0lead", target_0: "dep" })).ok).toBe(
      true,
    );
  });

  it("needs a deployment, and each only once", () => {
    const none = readAliasForm(form({ alias: "a" }));
    const twice = readAliasForm(
      form({ alias: "a", target_0: "d", target_1: "d" }),
    );

    expect(none.ok).toBe(false);
    expect(twice).toEqual({
      ok: false,
      errors: ["A deployment can appear only once in an alias."],
    });
  });

  it("reports every problem at once", () => {
    const result = readAliasForm(form({ alias: "Bad Name" }));

    expect(result.ok).toBe(false);
    if (!result.ok) expect(result.errors).toHaveLength(2);
  });
});
