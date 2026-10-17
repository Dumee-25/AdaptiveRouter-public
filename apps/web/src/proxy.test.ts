import { NextRequest } from "next/server";
import { describe, expect, it } from "vitest";

import { config, proxy } from "@/proxy";

function request(path: string, cookie?: string): NextRequest {
  return new NextRequest(`http://console.test${path}`, {
    headers: cookie ? { cookie } : {},
  });
}

describe("proxy", () => {
  it("sends a signed-out visitor to sign in, remembering where they were going", () => {
    const response = proxy(request("/console/keys?status=active"));

    expect(response.status).toBe(307);
    const location = new URL(response.headers.get("location") ?? "");
    expect(location.pathname).toBe("/login");
    expect(location.searchParams.get("next")).toBe(
      "/console/keys?status=active",
    );
  });

  it("lets anyone with a session cookie through (the API decides if it is still good)", () => {
    const response = proxy(request("/console", "tenax_session=anything"));

    expect(response.status).toBe(200);
    expect(response.headers.get("x-middleware-next")).toBe("1");
  });

  it("ignores other cookies", () => {
    const response = proxy(request("/console", "tenax_org=abc; other=1"));

    expect(response.status).toBe(307);
  });

  it("guards the console and nothing else", () => {
    expect(config.matcher).toEqual(["/console", "/console/:path*"]);
  });
});
