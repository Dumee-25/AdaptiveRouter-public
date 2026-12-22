import { describe, expect, it } from "vitest";

import {
  canaryReason,
  canaryServing,
  canaryStatus,
  consistency,
  durationInterval,
  findingLabel,
  liveShadowPhase,
  points,
  pointsInterval,
  rate,
  rateInterval,
  readCanary,
  readCanaryPercent,
  readLiveShadow,
  signedDuration,
  signedUsd,
} from "@/lib/adaptive";
import type { CanaryOut, LiveShadowState } from "@/lib/control-api.types";

function form(fields: Record<string, string>): FormData {
  const data = new FormData();
  for (const [name, value] of Object.entries(fields)) data.set(name, value);
  return data;
}

const interval = { confidence: 0.95, lower: 0.037, upper: 0.232 };

describe("measured differences", () => {
  it("always say which way, and in percentage points", () => {
    expect(points(0.1375)).toBe("+13.8 points");
    expect(points(-0.425)).toBe("−42.5 points");
    expect(points(0)).toBe("0.0 points");
    expect(pointsInterval(interval)).toBe("95% interval +3.7 to +23.2");
    expect(rateInterval(interval)).toBe("95% interval 3.7% to 23.2%");
  });

  it("are never invented when there is no data", () => {
    expect(rate(null)).toBe("no data");
    expect(points(undefined)).toBe("no data");
    expect(signedDuration(null)).toBe("no data");
    expect(signedUsd(null)).toBe("no data");
    expect(pointsInterval(null)).toBe("no interval");
    expect(durationInterval(null)).toBe("too few pairs for an interval");
  });

  it("keep the sign of time and money, and every digit of money", () => {
    expect(signedDuration(-40)).toBe("−40 ms");
    expect(signedDuration(1500)).toBe("+1.5 s");
    expect(signedUsd("-0.000123")).toBe("−$0.000123");
    expect(signedUsd("0.5")).toBe("+$0.50");
    expect(signedUsd("0")).toBe("$0.00");
  });

  it("do not word a difference that was not shown as equality", () => {
    expect(findingLabel("not_shown").text).toBe("No difference shown");
    expect(findingLabel("higher").text).toContain("Higher");
    expect(findingLabel("lower").tone).toBe("bad");
    expect(consistency(null).text).toBe("Too little to judge");
    expect(consistency(false).text).toBe("Off");
  });
});

describe("a canary", () => {
  const canary: CanaryOut = {
    id: "c",
    policy: "interactive",
    baseline_version: 1,
    candidate_version: 2,
    percent: 10,
    guardrails: {
      min_samples: 50,
      max_failure_rate_increase: "0.02",
      max_latency_p95_ratio: "1.5",
      max_mean_cost_ratio: null,
    },
    status: "running",
    end_reason: null,
    created_at: "2026-01-01T00:00:00Z",
    stage_started_at: "2026-01-01T00:00:00Z",
    checked_at: null,
    candidate_served: false,
    ended_at: null,
  };

  it("says whether the candidate is really being served", () => {
    expect(canaryServing(canary).message).toContain("first guardrail check");
    expect(
      canaryServing({ ...canary, checked_at: "2026-01-01T00:00:00Z" }).message,
    ).toContain("have not been checked");
    expect(
      canaryServing({ ...canary, candidate_served: true }).message,
    ).toContain("About 10%");
  });

  it("shows an unknown status or reason as it is", () => {
    expect(canaryStatus("rolled_back").text).toBe("Rolled back");
    expect(canaryStatus("new_status").text).toBe("new_status");
    expect(canaryReason("LATENCY_P95")).toContain("slower");
    expect(canaryReason("GUARDRAIL_FAILURE_RATE")).toContain("failed more");
    expect(canaryReason("SOMETHING")).toBe("SOMETHING");
  });
});

describe("the canary form", () => {
  const typed = {
    candidate_version: "2",
    percent: "10",
    min_samples: "50",
    max_failure_increase: "2.5",
    max_latency_ratio: "1.5",
    max_cost_ratio: "",
  };

  it("sends points as a fraction and an empty limit as not judged", () => {
    expect(readCanary(form(typed))).toEqual({
      ok: true,
      value: {
        candidate_version: 2,
        percent: 10,
        guardrails: {
          min_samples: 50,
          max_failure_rate_increase: "0.0250",
          max_latency_p95_ratio: "1.5",
          max_mean_cost_ratio: null,
        },
      },
    });
  });

  it.each([
    ["candidate_version", ""],
    ["percent", "0"],
    ["percent", "51"],
    ["percent", "many"],
    ["min_samples", "9"],
    ["max_failure_increase", "-1"],
    ["max_failure_increase", ""],
    ["max_latency_ratio", "0.5"],
    ["max_cost_ratio", "lots"],
  ])("refuses %s = %j instead of dropping the limit", (name, value) => {
    const read = readCanary(form({ ...typed, [name]: value }));
    expect(read.ok).toBe(false);
  });

  it("reads a new share", () => {
    expect(readCanaryPercent(form({ percent: "25" }))).toEqual({
      ok: true,
      value: 25,
    });
    expect(readCanaryPercent(form({ percent: "" })).ok).toBe(false);
  });
});

describe("live shadow", () => {
  const typed = {
    sample_percent: "5",
    expires_in_days: "7",
    daily_limit_usd: "1.50",
    confirm_billable: "on",
    confirm_content_sharing: "on",
  };

  it("is approved only with both confirmations ticked", () => {
    expect(readLiveShadow(form(typed))).toEqual({
      ok: true,
      value: {
        sample_percent: 5,
        expires_in_days: 7,
        daily_limit_usd: "1.50",
        confirm_billable: true,
        confirm_content_sharing: true,
      },
    });
    for (const box of ["confirm_billable", "confirm_content_sharing"]) {
      const data = form(typed);
      data.delete(box);
      expect(readLiveShadow(data).ok).toBe(false);
    }
  });

  it.each([
    ["sample_percent", "51"],
    ["expires_in_days", "31"],
    ["daily_limit_usd", ""],
  ])("refuses %s = %j", (name, value) => {
    expect(readLiveShadow(form({ ...typed, [name]: value })).ok).toBe(false);
  });

  it("is on only with an approval that has not expired", () => {
    const policy = { id: "p", name: "cheapest", version: 1 };
    const state = {
      shadow_policy: policy,
      approval: null,
      calls_today: 0,
      spent_today_usd: "0",
    } as unknown as LiveShadowState;
    const approval = (expired: boolean) =>
      ({ expired }) as unknown as LiveShadowState["approval"];
    expect(liveShadowPhase({ ...state, shadow_policy: null })).toBe(
      "no_policy",
    );
    expect(liveShadowPhase(state)).toBe("not_approved");
    expect(liveShadowPhase({ ...state, approval: approval(true) })).toBe(
      "expired",
    );
    expect(liveShadowPhase({ ...state, approval: approval(false) })).toBe("on");
  });
});
