import { describe, expect, it } from "vitest";

import {
  ApiError,
  CSRF_HEADER,
  parseApiError,
  rawRequest,
  request,
  type FetchLike,
} from "@/lib/api-client";

const BASE = "http://control-api.test:8081/";

interface Sent {
  url: string;
  init: RequestInit;
}

function fake(respond: (sent: Sent) => Response | Promise<Response>): {
  fetchImpl: FetchLike;
  sent: Sent[];
} {
  const sent: Sent[] = [];
  const fetchImpl: FetchLike = async (url, init = {}) => {
    const entry = { url, init };
    sent.push(entry);
    return respond(entry);
  };
  return { fetchImpl, sent };
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function headersOf(sent: Sent): Record<string, string> {
  return sent.init.headers as Record<string, string>;
}

describe("request", () => {
  it("joins the base and path and sends the session as a cookie", async () => {
    const { fetchImpl, sent } = fake(() => json({ ok: true }));

    const result = await request<{ ok: boolean }>(
      { baseUrl: BASE, fetchImpl },
      "/api/v1/me",
      { auth: { token: "tok-123" } },
    );

    expect(result).toEqual({ ok: true });
    expect(sent[0]!.url).toBe("http://control-api.test:8081/api/v1/me");
    expect(headersOf(sent[0]!).cookie).toBe("tenax_session=tok-123");
    expect(headersOf(sent[0]!)[CSRF_HEADER]).toBeUndefined(); // reads need none
  });

  it("builds a query string and leaves out empty values", async () => {
    const { fetchImpl, sent } = fake(() => json({}));

    await request({ baseUrl: BASE, fetchImpl }, "/api/v1/providers", {
      query: {
        organization_id: "o1",
        limit: 20,
        offset: undefined,
        note: null,
      },
    });

    expect(sent[0]!.url).toBe(
      "http://control-api.test:8081/api/v1/providers?organization_id=o1&limit=20",
    );
  });

  it("sends the CSRF token and a JSON body for changes", async () => {
    const { fetchImpl, sent } = fake(() => json({ id: "1" }, 201));

    await request({ baseUrl: BASE, fetchImpl }, "/api/v1/projects", {
      method: "POST",
      body: { name: "Support" },
      auth: { token: "t", csrf: "c" },
    });

    const headers = headersOf(sent[0]!);
    expect(headers[CSRF_HEADER]).toBe("c");
    expect(headers["content-type"]).toBe("application/json");
    expect(sent[0]!.init.body).toBe('{"name":"Support"}');
    expect(sent[0]!.init.method).toBe("POST");
  });

  it("refuses to make a change without a CSRF token", async () => {
    const { fetchImpl, sent } = fake(() => json({}));

    await expect(
      request({ baseUrl: BASE, fetchImpl }, "/api/v1/projects", {
        method: "POST",
        body: {},
        auth: { token: "t" },
      }),
    ).rejects.toThrow("CSRF");
    expect(sent).toHaveLength(0);
  });

  it("returns undefined for a 204", async () => {
    const { fetchImpl } = fake(() => new Response(null, { status: 204 }));

    const result = await request(
      { baseUrl: BASE, fetchImpl },
      "/api/v1/auth/logout",
      { method: "POST", auth: { token: "t", csrf: "c" } },
    );

    expect(result).toBeUndefined();
  });

  it("never follows a redirect or caches", async () => {
    const { fetchImpl, sent } = fake(() => json({}));

    await request({ baseUrl: BASE, fetchImpl }, "/api/v1/me");

    expect(sent[0]!.init.redirect).toBe("manual");
    expect(sent[0]!.init.cache).toBe("no-store");
  });

  it("turns the API's error envelope into an ApiError", async () => {
    const { fetchImpl } = fake(() =>
      json(
        {
          error: {
            code: "FORBIDDEN",
            message: "Your role does not permit this.",
            request_id: "req_abc",
            retryable: false,
          },
        },
        403,
      ),
    );

    const failure = await request(
      { baseUrl: BASE, fetchImpl },
      "/api/v1/x",
    ).catch((error: unknown) => error);

    expect(failure).toBeInstanceOf(ApiError);
    const error = failure as ApiError;
    expect([
      error.status,
      error.code,
      error.requestId,
      error.retryable,
    ]).toEqual([403, "FORBIDDEN", "req_abc", false]);
    expect(error.message).toBe("Your role does not permit this.");
  });

  it("reports an unreachable API as a retryable ApiError, naming nothing", async () => {
    const fetchImpl: FetchLike = async () => {
      throw new TypeError("connect ECONNREFUSED 10.0.0.5:8081");
    };

    const failure = (await request(
      { baseUrl: BASE, fetchImpl },
      "/api/v1/me",
    ).catch((error: unknown) => error)) as ApiError;

    expect(failure.code).toBe("UNAVAILABLE");
    expect(failure.retryable).toBe(true);
    expect(failure.message).not.toContain("10.0.0.5");
  });

  it("does not trust a 2xx body that is not JSON", async () => {
    const { fetchImpl } = fake(() => new Response("<html>", { status: 200 }));

    await expect(
      request({ baseUrl: BASE, fetchImpl }, "/api/v1/me"),
    ).rejects.toBeInstanceOf(ApiError);
  });
});

describe("rawRequest", () => {
  it("returns the response untouched, for the caller that needs its headers", async () => {
    const response = new Response("{}", {
      status: 200,
      headers: { "set-cookie": "tenax_session=abc; Max-Age=60" },
    });
    const { fetchImpl } = fake(() => response);

    const result = await rawRequest(
      { baseUrl: BASE, fetchImpl },
      "/api/v1/auth/login",
      {
        method: "POST",
        body: { email: "a@b.example", password: "x" },
      },
    );

    expect(result.headers.getSetCookie()).toEqual([
      "tenax_session=abc; Max-Age=60",
    ]);
  });
});

describe("parseApiError", () => {
  it("keeps a real envelope", () => {
    const error = parseApiError(
      409,
      JSON.stringify({
        error: {
          code: "CONFLICT",
          message: "Taken.",
          request_id: "req_1",
          retryable: false,
        },
      }),
    );

    expect([error.status, error.code, error.message]).toEqual([
      409,
      "CONFLICT",
      "Taken.",
    ]);
  });

  it("falls back to a generic message for anything else, never echoing the body", () => {
    const error = parseApiError(
      502,
      "<html>upstream secret-host.internal said no</html>",
    );

    expect(error.code).toBe("INTERNAL_ERROR");
    expect(error.retryable).toBe(true);
    expect(error.message).not.toContain("secret-host");
  });

  it("has a sensible message for common statuses", () => {
    expect(parseApiError(401, "").message).toBe("You are not signed in.");
    expect(parseApiError(429, "{}").message).toContain("Too many");
    expect(parseApiError(418, "").message).toBe(
      "The request could not be processed.",
    );
  });
});
