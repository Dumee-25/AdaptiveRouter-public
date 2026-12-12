/**
 * The two form-post routes that sign someone in.
 *
 * They are the one place the web server handles a password, so the properties
 * worth pinning are the security ones: a cross-site post does nothing, a link
 * cannot choose where the person lands, the session token goes only into an
 * HttpOnly cookie, and nothing typed is reflected back in a URL.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { POST as signIn } from "@/app/auth/login/route";
import { POST as signUp } from "@/app/auth/signup/route";

const ORIGIN = "http://console.test";

interface Sent {
  url: string;
  init: RequestInit;
}

let sent: Sent[];
let respond: (sent: Sent) => Response;

beforeEach(() => {
  sent = [];
  process.env.CONTROL_API_INTERNAL_URL = "http://control-api.test:8081";
  process.env.APP_ENV = "development";
  delete process.env.TENAX_COOKIE_SECURE;
  respond = () => new Response("{}", { status: 500 });
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    const entry = { url, init };
    sent.push(entry);
    return respond(entry);
  });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

function post(
  path: string,
  fields: Record<string, string>,
  headers: Record<string, string> = {},
) {
  const body = new URLSearchParams(fields);
  return new Request(`${ORIGIN}${path}`, {
    method: "POST",
    headers: {
      host: "console.test",
      origin: ORIGIN,
      "content-type": "application/x-www-form-urlencoded",
      ...headers,
    },
    body,
  });
}

function session(token = "tok_abc123", maxAge = 43_200): Response {
  return new Response(
    JSON.stringify({ csrf_token: "c", user: {}, expires_at: "x" }),
    {
      status: 200,
      headers: {
        "content-type": "application/json",
        "set-cookie": `tenax_session=${token}; Max-Age=${maxAge}; HttpOnly; Path=/; SameSite=lax`,
      },
    },
  );
}

function apiError(status: number, code: string): Response {
  return new Response(
    JSON.stringify({
      error: { code, message: "no", request_id: "req_1", retryable: false },
    }),
    { status },
  );
}

describe("POST /auth/login", () => {
  it("signs in and holds the token in an HttpOnly cookie, then goes where it was asked", async () => {
    respond = () => session("tok_secret_value");

    const response = await signIn(
      post("/auth/login", {
        email: " a@b.example ",
        password: "pw",
        next: "/console/keys",
      }),
    );

    expect(response.status).toBe(303);
    expect(response.headers.get("location")).toBe("/console/keys");
    const cookie = response.headers.get("set-cookie") ?? "";
    expect(cookie).toContain("tenax_session=tok_secret_value");
    expect(cookie.toLowerCase()).toContain("httponly");
    expect(cookie.toLowerCase()).toContain("samesite=lax");
    expect(cookie.toLowerCase()).toContain("max-age=43200");
    expect(cookie.toLowerCase()).not.toContain("secure"); // development over plain HTTP
    // the control API was asked with the trimmed e-mail and the password, as JSON
    expect(JSON.parse(String(sent[0]!.init.body))).toEqual({
      email: "a@b.example",
      password: "pw",
    });
    expect(sent[0]!.url).toBe("http://control-api.test:8081/api/v1/auth/login");
  });

  it("marks the cookie Secure everywhere but development", async () => {
    process.env.APP_ENV = "production";
    respond = () => session();

    const response = await signIn(
      post("/auth/login", { email: "a@b.example", password: "pw" }),
    );

    expect(response.headers.get("set-cookie")?.toLowerCase()).toContain(
      "secure",
    );
  });

  it("lets TENAX_COOKIE_SECURE decide", async () => {
    process.env.TENAX_COOKIE_SECURE = "true";
    respond = () => session();

    const response = await signIn(
      post("/auth/login", { email: "a@b.example", password: "pw" }),
    );

    expect(response.headers.get("set-cookie")?.toLowerCase()).toContain(
      "secure",
    );
  });

  it("does nothing for a post from another site", async () => {
    const response = await signIn(
      post(
        "/auth/login",
        { email: "a@b.example", password: "pw" },
        { origin: "http://evil.test" },
      ),
    );

    expect(response.status).toBe(403);
    expect(sent).toHaveLength(0); // the password was never forwarded
    expect(response.headers.get("set-cookie")).toBeNull();
  });

  it("does nothing for a post with no Origin and no same-origin signal", async () => {
    const request = post("/auth/login", {
      email: "a@b.example",
      password: "pw",
    });
    request.headers.delete("origin");

    const response = await signIn(request);

    expect(response.status).toBe(403);
    expect(sent).toHaveLength(0);
  });

  it.each([
    ["https://evil.example/console", "/console"],
    ["//evil.example", "/console"],
    ["/login", "/console"],
    ["/console/../../etc", "/console"],
  ])("will not be sent to %s by a link", async (next, expected) => {
    respond = () => session();

    const response = await signIn(
      post("/auth/login", { email: "a@b.example", password: "pw", next }),
    );

    expect(response.headers.get("location")).toBe(expected);
  });

  it("sends a wrong password back with a reason, never the e-mail or the password", async () => {
    respond = () => apiError(401, "UNAUTHORIZED");

    const response = await signIn(
      post("/auth/login", {
        email: "who@b.example",
        password: "hunter2",
        next: "/console/team",
      }),
    );

    expect(response.status).toBe(303);
    const location = response.headers.get("location") ?? "";
    expect(location).toBe("/login?error=invalid&next=%2Fconsole%2Fteam");
    expect(location).not.toContain("who@b.example");
    expect(location).not.toContain("hunter2");
    expect(response.headers.get("set-cookie")).toBeNull();
  });

  it.each([
    [429, "RATE_LIMITED", "locked"],
    [503, "UNAVAILABLE", "unavailable"],
    [500, "INTERNAL_ERROR", "failed"],
  ])("explains a %s from the API as %s", async (status, code, reason) => {
    respond = () => apiError(status, code);

    const response = await signIn(
      post("/auth/login", { email: "a@b.example", password: "pw" }),
    );

    expect(response.headers.get("location")).toContain(`error=${reason}`);
  });

  it("reports an unreachable control API without a session", async () => {
    vi.stubGlobal("fetch", async () => {
      throw new TypeError("connect ECONNREFUSED 10.1.2.3:8081");
    });

    const response = await signIn(
      post("/auth/login", { email: "a@b.example", password: "pw" }),
    );

    expect(response.headers.get("location")).toContain("error=unavailable");
    expect(response.headers.get("location")).not.toContain("10.1.2.3");
    expect(response.headers.get("set-cookie")).toBeNull();
  });

  it("does not start a session if the API says yes but sets no cookie", async () => {
    respond = () => new Response("{}", { status: 200 });

    const response = await signIn(
      post("/auth/login", { email: "a@b.example", password: "pw" }),
    );

    expect(response.headers.get("location")).toContain("error=failed");
    expect(response.headers.get("set-cookie")).toBeNull();
  });

  it("asks nothing of the API for an empty form", async () => {
    const response = await signIn(
      post("/auth/login", { email: "", password: "" }),
    );

    expect(response.headers.get("location")).toContain("error=invalid");
    expect(sent).toHaveLength(0);
  });
});

describe("POST /auth/signup", () => {
  it("creates the account, signs it in and starts at the console", async () => {
    respond = ({ url }) =>
      url.endsWith("/auth/signup")
        ? new Response(
            JSON.stringify({
              id: "u",
              email: "n@b.example",
              display_name: null,
            }),
            {
              status: 201,
            },
          )
        : session("tok_new_user");

    const response = await signUp(
      post("/auth/signup", {
        email: "n@b.example",
        password: "a long enough passphrase",
        display_name: "New",
      }),
    );

    expect(response.status).toBe(303);
    expect(response.headers.get("location")).toBe("/console");
    expect(response.headers.get("set-cookie")).toContain(
      "tenax_session=tok_new_user",
    );
    expect(sent.map((s) => s.url.split("/api/v1")[1])).toEqual([
      "/auth/signup",
      "/auth/login",
    ]);
    expect(JSON.parse(String(sent[0]!.init.body)).display_name).toBe("New");
  });

  it.each([
    [409, "CONFLICT", "exists"],
    [403, "FORBIDDEN", "disabled"],
    [400, "INVALID_REQUEST", "invalid"],
    [429, "RATE_LIMITED", "locked"],
  ])("explains a %s as %s", async (status, code, reason) => {
    respond = () => apiError(status, code);

    const response = await signUp(
      post("/auth/signup", {
        email: "n@b.example",
        password: "a long enough passphrase",
      }),
    );

    expect(response.headers.get("location")).toBe(`/signup?error=${reason}`);
    expect(response.headers.get("set-cookie")).toBeNull();
  });

  it("does nothing for a post from another site", async () => {
    const response = await signUp(
      post(
        "/auth/signup",
        { email: "n@b.example", password: "x" },
        { origin: "http://evil.test" },
      ),
    );

    expect(response.status).toBe(403);
    expect(sent).toHaveLength(0);
  });

  it("sends the person to sign in by hand if the account was made but signing in failed", async () => {
    respond = ({ url }) =>
      url.endsWith("/auth/signup")
        ? new Response(
            JSON.stringify({
              id: "u",
              email: "n@b.example",
              display_name: null,
            }),
            {
              status: 201,
            },
          )
        : apiError(503, "UNAVAILABLE");

    const response = await signUp(
      post("/auth/signup", {
        email: "n@b.example",
        password: "a long enough passphrase",
      }),
    );

    expect(response.headers.get("location")).toBe("/login");
    expect(response.headers.get("set-cookie")).toBeNull();
  });
});

describe("the browser's address", () => {
  const headerSent = (index: number) =>
    (sent[index]!.init.headers as Record<string, string>)["x-tenax-client-ip"];

  it("is relayed to the control API on sign-in, from the closest proxy's entry", async () => {
    respond = () => session();

    await signIn(
      post(
        "/auth/login",
        { email: "a@b.example", password: "pw" },
        { "x-forwarded-for": "10.9.9.9, 203.0.113.7" },
      ),
    );

    expect(headerSent(0)).toBe("203.0.113.7");
  });

  it("is relayed on both calls a sign-up makes", async () => {
    respond = ({ url }) =>
      url.endsWith("/auth/signup")
        ? new Response(JSON.stringify({ id: "u" }), { status: 201 })
        : session();

    await signUp(
      post(
        "/auth/signup",
        { email: "n@b.example", password: "a long enough passphrase" },
        { "x-forwarded-for": "2001:db8::5" },
      ),
    );

    expect(sent).toHaveLength(2);
    expect(headerSent(0)).toBe("2001:db8::5");
    expect(headerSent(1)).toBe("2001:db8::5");
  });

  it("is left out when it is missing or is not an address", async () => {
    respond = () => apiError(401, "UNAUTHORIZED");

    await signIn(post("/auth/login", { email: "a@b.example", password: "pw" }));
    await signIn(
      post(
        "/auth/login",
        { email: "a@b.example", password: "pw" },
        { "x-forwarded-for": "203.0.113.1, not-an-address; x=1" },
      ),
    );

    expect(headerSent(0)).toBeUndefined();
    expect(headerSent(1)).toBeUndefined();
  });

  it("says a per-address limit plainly", async () => {
    respond = () => apiError(429, "RATE_LIMITED");

    const response = await signIn(
      post("/auth/login", { email: "a@b.example", password: "pw" }),
    );

    expect(response.headers.get("location")).toContain("error=locked");
  });
});
