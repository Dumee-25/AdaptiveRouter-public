import { describe, expect, it } from "vitest";

import { isSameOrigin } from "@/lib/origin";
import { can, PERMISSIONS, roleLabel } from "@/lib/permissions";
import { safeNextPath } from "@/lib/safe-redirect";
import { extractSessionCookie } from "@/lib/session-cookie";

describe("safeNextPath", () => {
  it("accepts paths inside the console", () => {
    expect(safeNextPath("/console")).toBe("/console");
    expect(safeNextPath("/console/providers")).toBe("/console/providers");
    expect(safeNextPath("/console/keys?status=active")).toBe(
      "/console/keys?status=active",
    );
    expect(safeNextPath("/console#top")).toBe("/console#top");
  });

  it.each([
    "https://evil.example/console",
    "//evil.example/console",
    "/\\evil.example",
    "/console//evil.example",
    "/console/../login",
    "/console/..",
    "/console/./keys",
    "/consolefoo",
    "/login",
    "/",
    "javascript:alert(1)",
    "/console/\u0000",
    "/console/\nSet-Cookie: x=y",
    "",
    "x".repeat(600),
  ])("falls back for %j", (value) => {
    expect(safeNextPath(value)).toBe("/console");
  });

  it("falls back for anything that is not a string", () => {
    expect(safeNextPath(undefined)).toBe("/console");
    expect(safeNextPath(["/console"])).toBe("/console");
    expect(safeNextPath(null, "/console/team")).toBe("/console/team");
  });
});

describe("isSameOrigin", () => {
  const headers = (init: Record<string, string>) => new Headers(init);

  it("accepts an Origin that names this host", () => {
    expect(
      isSameOrigin(
        headers({ host: "127.0.0.1:13000", origin: "http://127.0.0.1:13000" }),
      ),
    ).toBe(true);
  });

  it("compares hosts, not strings that merely start alike", () => {
    expect(
      isSameOrigin(
        headers({
          host: "tenax.test",
          origin: "https://tenax.test.evil.example",
        }),
      ),
    ).toBe(false);
    expect(
      isSameOrigin(
        headers({ host: "tenax.test", origin: "https://evil.example" }),
      ),
    ).toBe(false);
  });

  it("prefers the forwarded host behind a proxy", () => {
    expect(
      isSameOrigin(
        headers({
          host: "web:3000",
          "x-forwarded-host": "console.tenax.test",
          origin: "https://console.tenax.test",
        }),
      ),
    ).toBe(true);
  });

  it("refuses an opaque or malformed Origin", () => {
    expect(isSameOrigin(headers({ host: "tenax.test", origin: "null" }))).toBe(
      false,
    );
    expect(
      isSameOrigin(headers({ host: "tenax.test", origin: "not a url" })),
    ).toBe(false);
  });

  it("without an Origin, trusts only the browser's same-origin signal", () => {
    expect(
      isSameOrigin(
        headers({ host: "tenax.test", "sec-fetch-site": "same-origin" }),
      ),
    ).toBe(true);
    expect(
      isSameOrigin(
        headers({ host: "tenax.test", "sec-fetch-site": "cross-site" }),
      ),
    ).toBe(false);
    expect(isSameOrigin(headers({ host: "tenax.test" }))).toBe(false);
  });

  it("refuses a request that names no host", () => {
    expect(isSameOrigin(headers({ origin: "http://tenax.test" }))).toBe(false);
  });
});

describe("extractSessionCookie", () => {
  it("finds the session among other cookies, with its lifetime", () => {
    const found = extractSessionCookie(
      [
        "other=1; Path=/",
        "tenax_session=abc123_-; Max-Age=43200; HttpOnly; Path=/; SameSite=lax",
      ],
      "tenax_session",
    );

    expect(found).toEqual({ value: "abc123_-", maxAgeSeconds: 43200 });
  });

  it("has no lifetime if none was given", () => {
    expect(
      extractSessionCookie(["tenax_session=abc; HttpOnly"], "tenax_session"),
    ).toEqual({
      value: "abc",
      maxAgeSeconds: null,
    });
  });

  it("ignores a deletion and an unrelated cookie", () => {
    expect(
      extractSessionCookie(["tenax_session=; Max-Age=0"], "tenax_session"),
    ).toBeNull();
    expect(
      extractSessionCookie(["tenax_session2=abc"], "tenax_session"),
    ).toBeNull();
    expect(extractSessionCookie([], "tenax_session")).toBeNull();
  });
});

describe("permissions", () => {
  it("checks a granted list", () => {
    const granted = ["keys.read", "keys.create"];

    expect(can(granted, PERMISSIONS.keysCreate)).toBe(true);
    expect(can(granted, PERMISSIONS.keysRevoke)).toBe(false);
  });

  it("names roles for people", () => {
    expect(roleLabel("admin")).toBe("Administrator");
    expect(roleLabel("something-new")).toBe("something-new");
  });
});
