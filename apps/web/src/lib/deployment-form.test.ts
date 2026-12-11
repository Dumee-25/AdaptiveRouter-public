import { describe, expect, it } from "vitest";

import type { DeploymentOut } from "@/lib/control-api.types";
import {
  createBody,
  readDeploymentForm,
  updateBody,
  type DeploymentFields,
} from "@/lib/deployment-form";

function form(values: Record<string, string>): FormData {
  const data = new FormData();
  for (const [name, value] of Object.entries(values)) data.set(name, value);
  return data;
}

const BASIC = {
  name: "fast",
  provider_account_id: "prov-1",
  model_id: "gpt-small",
  cap_chat: "on",
  cap_streaming: "on",
};

function parsed(values: Record<string, string>): DeploymentFields {
  const result = readDeploymentForm(form({ ...BASIC, ...values }));
  if (!result.ok) throw new Error(result.errors.join("; "));
  return result.fields;
}

describe("readDeploymentForm", () => {
  it("reads the basics and treats unticked capabilities as unsupported", () => {
    const fields = parsed({});

    expect(fields.name).toBe("fast");
    expect(fields.providerId).toBe("prov-1");
    expect(fields.modelId).toBe("gpt-small");
    expect(fields.capabilities).toEqual({
      chat: true,
      streaming: true,
      stream_usage: false,
      system_messages: false,
      developer_role: false,
    });
    expect(fields.price).toBeNull();
    expect(fields.latency).toBeNull();
    expect(fields.region).toBeNull();
  });

  it("keeps prices as the text typed, so no precision is lost", () => {
    const fields = parsed({
      price_input: "0.150000",
      price_output: "0.6",
      price_source: "provider_list_price",
      price_verified: "on",
    });

    expect(fields.price).toEqual({
      input: "0.150000",
      output: "0.6",
      source: "provider_list_price",
      verified: true,
    });
  });

  it("defaults a price to declared, not verified", () => {
    const fields = parsed({ price_input: "1", price_output: "2" });

    expect(fields.price?.source).toBe("admin_declared");
    expect(fields.price?.verified).toBe(false);
  });

  it("wants both prices or neither", () => {
    const result = readDeploymentForm(form({ ...BASIC, price_input: "1" }));

    expect(result).toEqual({
      ok: false,
      errors: ["Give both the input and the output price, or neither."],
    });
  });

  it("wants both latency numbers or neither", () => {
    const result = readDeploymentForm(
      form({ ...BASIC, latency_ttfb_ms: "300" }),
    );

    expect(result.ok).toBe(false);
  });

  it("refuses a number that is not one, instead of quietly sending null", () => {
    const result = readDeploymentForm(
      form({
        ...BASIC,
        context_window: "eight thousand",
        timeout_connect: "soon",
        reliability: "high",
        max_output_tokens: "12.5",
      }),
    );

    expect(result.ok).toBe(false);
    if (!result.ok) {
      expect(result.errors).toHaveLength(4);
      expect(result.errors.join(" ")).toContain("context window");
      expect(result.errors.join(" ")).toContain("connect timeout");
      expect(result.errors.join(" ")).toContain("Reliability");
      expect(result.errors.join(" ")).toContain("output limit");
    }
  });

  it("reads timeouts and leaves the empty ones to the gateway's defaults", () => {
    const fields = parsed({
      timeout_first_byte: "60",
      timeout_deadline: "120.5",
    });

    expect(fields.timeouts).toEqual({
      connect_seconds: null,
      first_byte_seconds: 60,
      stream_idle_seconds: null,
      request_deadline_seconds: 120.5,
    });
  });
});

describe("createBody", () => {
  it("builds the API's request, with the organization from the session", () => {
    const body = createBody(
      "org-9",
      parsed({
        region: "eu-west",
        region_verified: "on",
        context_window: "8192",
        price_input: "0.15",
        price_output: "0.60",
        latency_ttfb_ms: "250",
        latency_ms_per_token: "6",
        reliability: "0.97",
      }),
    );

    expect(body).toMatchObject({
      organization_id: "org-9",
      provider_account_id: "prov-1",
      name: "fast",
      model_id: "gpt-small",
      region: "eu-west",
      region_verified: true,
      context_window: 8192,
      max_output_tokens: null,
      reliability_prior: 0.97,
      rate_card: { input_per_million: "0.15", output_per_million: "0.60" },
      latency_prior: {
        ttfb_ms: 250,
        ms_per_output_token: "6",
        verified: false,
      },
    });
  });

  it("sends no price and no latency prior when none was given", () => {
    const body = createBody("org-9", parsed({}));

    expect(body.rate_card).toBeNull();
    expect(body.latency_prior).toBeNull();
  });
});

function deployment(overrides: Partial<DeploymentOut> = {}): DeploymentOut {
  return {
    id: "d1",
    organization_id: "org-9",
    provider_account_id: "prov-1",
    provider_name: "p",
    vendor: "mock",
    name: "fast",
    model_id: "gpt-small",
    region: "eu-west",
    region_verified: true,
    enabled: true,
    capability_version: 1,
    capabilities: {
      chat: true,
      streaming: true,
      stream_usage: false,
      system_messages: false,
      developer_role: false,
    },
    context_window: 8192,
    max_output_tokens: null,
    rate_card: {
      currency: "USD",
      input_per_million: "0.150000",
      output_per_million: "0.600000",
      source: "admin_declared",
      verified: false,
      valid_from: "2026-10-01",
    },
    latency_prior: {
      ttfb_ms: 250,
      ms_per_output_token: "6.0000",
      verified: false,
    },
    reliability_prior: 0.97,
    timeouts: {},
    max_concurrency: null,
    rate_limit_rpm: null,
    last_health: null,
    created_at: "2026-10-01T00:00:00Z",
    updated_at: "2026-10-01T00:00:00Z",
    ...overrides,
  };
}

const SAME = {
  region: "eu-west",
  region_verified: "on",
  context_window: "8192",
  price_input: "0.15",
  price_output: "0.6",
  latency_ttfb_ms: "250",
  latency_ms_per_token: "6",
  reliability: "0.97",
};

describe("updateBody", () => {
  it("is empty when nothing changed, however the numbers were written", () => {
    expect(updateBody(deployment(), parsed(SAME))).toEqual({});
  });

  it("sends only the field that changed", () => {
    const body = updateBody(
      deployment(),
      parsed({ ...SAME, region: "us-east" }),
    );

    expect(body).toEqual({ region: "us-east" });
  });

  it("sends the model and capabilities, which start a new capability version", () => {
    const body = updateBody(
      deployment(),
      parsed({ ...SAME, model_id: "gpt-large", cap_system_messages: "on" }),
    );

    expect(body.model_id).toBe("gpt-large");
    expect(body.capabilities).toMatchObject({
      chat: true,
      system_messages: true,
    });
  });

  it("adds a price only when it differs, and never erases one by leaving it blank", () => {
    const unchanged = updateBody(deployment(), parsed({ ...SAME }));
    const blank = updateBody(
      deployment(),
      parsed({ ...SAME, price_input: "", price_output: "" }),
    );
    const changed = updateBody(
      deployment(),
      parsed({ ...SAME, price_input: "0.2" }),
    );

    expect(unchanged.rate_card).toBeUndefined();
    expect(blank.rate_card).toBeUndefined();
    expect(changed.rate_card).toMatchObject({
      input_per_million: "0.2",
      output_per_million: "0.6",
    });
  });

  it("clears a limit that was emptied, and a latency prior that was removed", () => {
    const body = updateBody(
      deployment(),
      parsed({
        ...SAME,
        context_window: "",
        latency_ttfb_ms: "",
        latency_ms_per_token: "",
      }),
    );

    expect(body.context_window).toBeNull();
    expect(body.latency_prior).toBeNull();
  });

  it("sends capacity on its own, without touching the capability profile", () => {
    const body = updateBody(
      deployment({ rate_limit_rpm: 600 }),
      parsed({ ...SAME, max_concurrency: "8" }),
    );

    expect(body).toEqual({ max_concurrency: 8, rate_limit_rpm: null });
  });

  it("refuses capacity that is not a whole number", () => {
    const result = readDeploymentForm(
      form({ ...SAME, max_concurrency: "2.5" }),
    );

    expect(result.ok).toBe(false);
  });

  it("replaces the timeouts as a set when any of them changed", () => {
    const body = updateBody(
      deployment(),
      parsed({ ...SAME, timeout_first_byte: "60" }),
    );

    expect(body.timeouts).toEqual({
      connect_seconds: null,
      first_byte_seconds: 60,
      stream_idle_seconds: null,
      request_deadline_seconds: null,
    });
  });
});
