import { describe, expect, it } from "vitest";

import {
  attemptOutcome,
  bucketLabel,
  costSource,
  formatCount,
  formatTokens,
  niceMax,
  oneOf,
  outcomesOf,
  projectOf,
  rangeOf,
  requestIdOf,
  requestStatus,
  sinceFor,
  skipReason,
  ticks,
  tokenOf,
  withParams,
} from "@/lib/insights";

const NOW = new Date("2026-10-13T09:00:00Z");

describe("windows", () => {
  it("only accepts the offered ranges", () => {
    expect(rangeOf("7d").hours).toBe(168);
    expect(rangeOf("2y").id).toBe("24h");
    expect(rangeOf(undefined, "7d").id).toBe("7d");
    expect(rangeOf(["1h", "7d"]).id).toBe("24h");
  });

  it("starts the window that long before now, in UTC", () => {
    expect(sinceFor(rangeOf("1h"), NOW)).toBe("2026-10-13T08:00:00.000Z");
    expect(sinceFor(rangeOf("30d"), NOW)).toBe("2026-09-13T09:00:00.000Z");
  });
});

describe("URL parameters", () => {
  it("keep only known values", () => {
    expect(oneOf("model", ["project", "model"] as const, "project")).toBe(
      "model",
    );
    expect(oneOf("tenant", ["project", "model"] as const, "project")).toBe(
      "project",
    );
    expect(projectOf("p1", [{ id: "p1" }])).toBe("p1");
    expect(projectOf("p2", [{ id: "p1" }])).toBe("");
  });

  it("reject free text that is not a name", () => {
    expect(tokenOf(" mock-claude ")).toBe("mock-claude");
    expect(tokenOf("CIRCUIT_OPEN")).toBe("CIRCUIT_OPEN");
    expect(tokenOf("<script>")).toBe("");
    expect(tokenOf("a".repeat(64))).toBe("");
  });

  it("accept only gateway request ids", () => {
    const id = `req_${"a1".repeat(16)}`;
    expect(requestIdOf(id)).toBe(id);
    expect(requestIdOf("req_123")).toBe("");
    expect(requestIdOf("../etc")).toBe("");
  });

  it("build links that drop empty parameters", () => {
    expect(
      withParams("/x", { range: "7d", project: "" }, { offset: "50" }),
    ).toBe("/x?range=7d&offset=50");
    expect(withParams("/x", { range: "7d" }, { range: "" })).toBe("/x");
  });
});

describe("words and symbols", () => {
  it("never leave a status to colour alone", () => {
    for (const status of [
      "succeeded",
      "failed",
      "rejected",
      "interrupted",
      "cancelled",
      "in_progress",
    ]) {
      const shown = requestStatus(status);
      expect(shown.symbol).not.toBe("");
      expect(shown.text).not.toBe("");
    }
    expect(attemptOutcome("skipped")).toMatchObject({
      symbol: "↷",
      text: "Skipped",
    });
    expect(requestStatus("strange").text).toBe("strange");
  });

  it("name skip reasons and keep unknown codes as they are", () => {
    expect(skipReason("CIRCUIT_OPEN")).toBe("Circuit breaker open");
    expect(skipReason("SOMETHING_NEW")).toBe("SOMETHING_NEW");
  });

  it("label upper-bound cost as uncertain", () => {
    expect(costSource("reservation_upper_bound", true)).toMatch(/uncertain/);
    expect(costSource("calculated_from_reported_usage", false)).toMatch(
      /reported usage/,
    );
  });
});

describe("numbers", () => {
  it("compacts large counts only", () => {
    expect(formatCount(1284)).toBe("1,284");
    expect(formatCount(12_900)).toBe("12.9K");
    expect(formatCount(4_200_000)).toBe("4.2M");
    expect(formatCount(150_000)).toBe("150K");
  });

  it("keeps upper-bound tokens apart from reported ones", () => {
    expect(formatTokens(1200, 0)).toBe("1,200");
    expect(formatTokens(1200, 4096)).toBe(
      "1,200 reported + ≤ 4,096 upper bound",
    );
  });

  it("picks clean axis maxima and ticks", () => {
    expect(niceMax(0)).toBe(1);
    expect(niceMax(7)).toBe(10);
    expect(niceMax(130)).toBe(200);
    expect(niceMax(0.0004)).toBe(0.0005);
    expect(ticks(200, 4)).toEqual([0, 50, 100, 150, 200]);
  });

  it("groups request statuses for the volume chart without losing any", () => {
    expect(
      outcomesOf({
        succeeded: 5,
        failed: 2,
        rejected: 1,
        in_progress: 1,
        cancelled: 0,
      }),
    ).toEqual({ succeeded: 5, notSucceeded: 3, inProgress: 1 });
  });

  it("labels buckets in UTC", () => {
    expect(bucketLabel("2026-10-13T06:00:00Z", "hour")).toBe("06:00");
    expect(bucketLabel("2026-10-06T00:00:00Z", "day")).toBe("Oct 6");
  });
});
