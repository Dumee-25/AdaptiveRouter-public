import { describe, expect, it } from "vitest";

import { formatUsd } from "@/lib/format";
import {
  readBudgetChange,
  readKeyLimits,
  readNewBudget,
} from "@/lib/spend-form";
import { budgetStatus } from "@/lib/status";

function form(values: Record<string, string>): FormData {
  const data = new FormData();
  for (const [name, value] of Object.entries(values)) data.set(name, value);
  return data;
}

describe("readKeyLimits", () => {
  it("sends all three limits, an empty field removing one", () => {
    const read = readKeyLimits(
      form({ rate_limit_rpm: "60", rate_limit_tpm: "" }),
    );

    expect(read).toEqual({
      ok: true,
      value: {
        rate_limit_rpm: 60,
        rate_limit_tpm: null,
        max_concurrent_requests: null,
      },
    });
  });

  it("refuses what is not a positive whole number instead of sending null", () => {
    for (const bad of ["2.5", "abc", "0", "-3"]) {
      expect(readKeyLimits(form({ rate_limit_rpm: bad })).ok).toBe(false);
    }
  });
});

describe("readNewBudget", () => {
  it("keeps the amount as text", () => {
    const read = readNewBudget(
      form({ period: "monthly", limit_usd: "12.50", limit_mode: "soft" }),
    );

    expect(read).toEqual({
      ok: true,
      value: { period: "monthly", limit_usd: "12.50", limit_mode: "soft" },
    });
  });

  it("refuses a period or mode that is not offered", () => {
    const read = readNewBudget(
      form({ period: "weekly", limit_usd: "1", limit_mode: "advisory" }),
    );

    expect(read.ok).toBe(false);
  });
});

describe("readBudgetChange", () => {
  const current = {
    limit_usd: "5",
    limit_mode: "hard",
    alert_threshold_percent: 80,
  };

  it("is empty when nothing changed, however the amount was written", () => {
    const read = readBudgetChange(
      form({
        limit_usd: "5.00",
        limit_mode: "hard",
        alert_threshold_percent: "80",
      }),
      current,
    );

    expect(read).toEqual({ ok: true, value: {} });
  });

  it("sends only what changed", () => {
    const read = readBudgetChange(
      form({
        limit_usd: "7",
        limit_mode: "hard",
        alert_threshold_percent: "90",
      }),
      current,
    );

    expect(read).toEqual({
      ok: true,
      value: { limit_usd: "7", alert_threshold_percent: 90 },
    });
  });

  it("refuses an alert threshold outside 1 to 100", () => {
    const read = readBudgetChange(
      form({
        limit_usd: "5",
        limit_mode: "hard",
        alert_threshold_percent: "101",
      }),
      current,
    );

    expect(read.ok).toBe(false);
  });
});

describe("formatUsd", () => {
  it("shows cents and never rounds small spend away", () => {
    expect(formatUsd("12.5")).toBe("$12.50");
    expect(formatUsd("0")).toBe("$0.00");
    expect(formatUsd("0.000123")).toBe("$0.000123");
    expect(formatUsd(null)).toBe("—");
  });
});

describe("budgetStatus", () => {
  it("says in words whether requests are being refused", () => {
    const exhausted = { exhausted: true, alert_reached: true };

    expect(budgetStatus("hard", exhausted).text).toMatch(/refused/);
    expect(budgetStatus("soft", exhausted).text).toMatch(/not enforced/);
    expect(
      budgetStatus("hard", { exhausted: false, alert_reached: true }).symbol,
    ).toBe("!");
  });
});
