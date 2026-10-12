import { describe, expect, it } from "vitest";

import {
  checkService,
  getServiceStatuses,
  serviceTargets,
  type ServiceTarget,
} from "./service-status";

const target: ServiceTarget = {
  id: "gateway",
  label: "Gateway",
  url: "http://gateway:8080/health/ready",
};
const fixedNow = () => new Date("2026-10-12T09:30:00.000Z");

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

describe("serviceTargets", () => {
  it("defaults to the Compose service names", () => {
    expect(serviceTargets({}).map((t) => t.url)).toEqual([
      "http://gateway:8080/health/ready",
      "http://control-api:8081/health/ready",
    ]);
  });

  it("reads the runtime environment and tolerates trailing slashes", () => {
    const targets = serviceTargets({
      GATEWAY_INTERNAL_URL: "http://127.0.0.1:9000/",
      CONTROL_API_INTERNAL_URL: "http://example.internal:9100",
    });
    expect(targets[0]?.url).toBe("http://127.0.0.1:9000/health/ready");
    expect(targets[1]?.url).toBe("http://example.internal:9100/health/ready");
  });
});

describe("checkService", () => {
  it("reports ok when the service is ready", async () => {
    const calls: string[] = [];
    const status = await checkService(target, {
      now: fixedNow,
      fetchImpl: async (url) => {
        calls.push(url);
        return jsonResponse({
          service: "gateway",
          status: "ok",
          checks: { dev_upstream: "ok" },
        });
      },
    });

    expect(calls).toEqual([target.url]);
    expect(status).toMatchObject({
      id: "gateway",
      state: "ok",
      httpStatus: 200,
      checks: { dev_upstream: "ok" },
      checkedAt: "2026-10-12T09:30:00.000Z",
    });
    expect(status.latencyMs).toBeTypeOf("number");
  });

  it("reports unavailable when the service says it is not ready", async () => {
    const status = await checkService(target, {
      now: fixedNow,
      fetchImpl: async () =>
        jsonResponse(
          { status: "unavailable", checks: { database: "failed" } },
          503,
        ),
    });

    expect(status).toMatchObject({
      state: "unavailable",
      httpStatus: 503,
      checks: { database: "failed" },
    });
  });

  it("does not trust a 200 whose body says unavailable", async () => {
    const status = await checkService(target, {
      fetchImpl: async () =>
        jsonResponse({ status: "unavailable", checks: {} }),
    });

    expect(status.state).toBe("unavailable");
  });

  it("reports unreachable when the connection fails", async () => {
    const status = await checkService(target, {
      now: fixedNow,
      fetchImpl: async () => {
        throw new TypeError("fetch failed");
      },
    });

    expect(status).toMatchObject({
      state: "unreachable",
      httpStatus: null,
      latencyMs: null,
      checks: {},
    });
  });

  it("reports unreachable when the request times out", async () => {
    const status = await checkService(target, {
      timeoutMs: 20,
      fetchImpl: (_url, init) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () =>
            reject(init.signal?.reason),
          );
        }),
    });

    expect(status.state).toBe("unreachable");
  });

  it.each([
    ["not JSON", new Response("<html>bad gateway</html>", { status: 502 })],
    ["wrong shape", jsonResponse({ hello: "world" })],
    [
      "non-string check",
      jsonResponse({ status: "ok", checks: { database: 1 } }),
    ],
  ])("reports unreachable for a body that is %s", async (_name, response) => {
    const status = await checkService(target, {
      fetchImpl: async () => response,
    });

    expect(status.state).toBe("unreachable");
    expect(status.httpStatus).toBe(response.status);
  });
});

describe("getServiceStatuses", () => {
  it("checks every target independently", async () => {
    const targets: ServiceTarget[] = [
      target,
      {
        id: "control-api",
        label: "Control API",
        url: "http://control-api:8081/health/ready",
      },
    ];
    const statuses = await getServiceStatuses({
      targets,
      fetchImpl: async (url) => {
        if (url.includes("control-api")) throw new TypeError("fetch failed");
        return jsonResponse({ status: "ok", checks: {} });
      },
    });

    expect(statuses.map((s) => [s.id, s.state])).toEqual([
      ["gateway", "ok"],
      ["control-api", "unreachable"],
    ]);
  });
});
