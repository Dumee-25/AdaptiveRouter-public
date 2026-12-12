import { describe, expect, it } from "vitest";

import { contentSecurityPolicy, securityHeaders } from "./security-headers";

function directives(policy: string): Map<string, string[]> {
  return new Map(
    policy.split("; ").map((part) => {
      const [name = "", ...values] = part.split(" ");
      return [name, values];
    }),
  );
}

describe("the Content-Security-Policy", () => {
  const production = directives(contentSecurityPolicy(false));

  it("loads nothing from another origin", () => {
    for (const [name, values] of production) {
      for (const value of values) {
        expect(
          value.startsWith("'") || value === "data:" || value === "blob:",
          `${name} ${value}`,
        ).toBe(true);
      }
    }
    expect(production.get("default-src")).toEqual(["'self'"]);
  });

  it("closes framing, plugins, base and form targets", () => {
    expect(production.get("frame-ancestors")).toEqual(["'none'"]);
    expect(production.get("frame-src")).toEqual(["'none'"]);
    expect(production.get("object-src")).toEqual(["'none'"]);
    expect(production.get("base-uri")).toEqual(["'self'"]);
    expect(production.get("form-action")).toEqual(["'self'"]);
  });

  it("allows eval and websockets only in development", () => {
    expect(production.get("script-src")).not.toContain("'unsafe-eval'");
    expect(production.get("connect-src")).toEqual(["'self'"]);
    const development = directives(contentSecurityPolicy(true));
    expect(development.get("script-src")).toContain("'unsafe-eval'");
  });

  it("is one header among the others", () => {
    const keys = securityHeaders(false).map((header) => header.key);
    expect(new Set(keys).size).toBe(keys.length);
    expect(keys).toContain("Content-Security-Policy");
    expect(keys).toContain("X-Frame-Options");
  });
});
