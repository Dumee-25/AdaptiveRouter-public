import { describe, expect, it } from "vitest";

import {
  kindLabel,
  ratePercent,
  readBenchmark,
  readEvaluationRun,
  readEvaluationSet,
  readItems,
  readPlayground,
  readReport,
} from "@/lib/lab";

function form(values: Array<[string, string]>): FormData {
  const data = new FormData();
  for (const [name, value] of values) data.append(name, value);
  return data;
}

describe("labels", () => {
  it("say how a run's numbers were obtained, in words and a symbol", () => {
    expect(kindLabel("simulated")).toEqual({
      tone: "neutral",
      symbol: "≈",
      text: "Simulated",
    });
    expect(kindLabel("live").text).toBe("Live measured");
    expect(kindLabel("replayed").text).toBe("Replayed");
  });

  it("show a missing rate as no data, never as zero", () => {
    expect(ratePercent("0.6667")).toBe("66.7%");
    expect(ratePercent(null)).toBe("no data");
  });
});

describe("readBenchmark", () => {
  it("reads a simulated comparison with pinned versions and baselines", () => {
    const read = readBenchmark(
      form([
        ["kind", "simulated"],
        ["name", "cost vs latency"],
        ["policy", "cost-first@2"],
        ["policy", "latency-first@1"],
        ["baseline_cheapest", "on"],
        ["baseline_fixed", "on"],
        ["baseline_fixed_alias", "mock-fast"],
        ["workload", "support-mix@1"],
        ["seed", "42"],
        ["repetitions", "3"],
      ]),
    );
    expect(read).toEqual({
      ok: true,
      value: {
        kind: "simulated",
        name: "cost vs latency",
        policies: [
          { name: "cost-first", version: 2 },
          { name: "latency-first", version: 1 },
        ],
        baselines: [
          { strategy: "cheapest" },
          { strategy: "fixed", alias: "mock-fast" },
        ],
        workload: { name: "support-mix", version: 1 },
        seed: 42,
        repetitions: 3,
      },
    });
  });

  it("reads a replay window as UTC and sends no workload", () => {
    const read = readBenchmark(
      form([
        ["kind", "replayed"],
        ["name", "yesterday"],
        ["policy", "cost-first@2"],
        ["window_start", "2026-12-01T00:00"],
        ["window_end", "2026-12-02T00:00"],
        ["workload", "support-mix@1"],
      ]),
    );
    expect(read.ok && read.value.window).toEqual({
      start: "2026-12-01T00:00:00Z",
      end: "2026-12-02T00:00:00Z",
    });
    expect(read.ok && read.value.workload).toBeUndefined();
  });

  it("refuses a live run without a confirmation or a limit", () => {
    const read = readBenchmark(
      form([
        ["kind", "live"],
        ["name", "live"],
        ["policy", "cost-first@2"],
        ["workload", "support-mix@1"],
      ]),
    );
    expect(read.ok).toBe(false);
    expect(!read.ok && read.errors).toEqual([
      "Confirm that a live run calls models and may be billed.",
      "A live run needs a spending limit.",
    ]);
  });

  it("names what is missing, and never sends a seed that is not a whole number", () => {
    const read = readBenchmark(
      form([
        ["kind", "simulated"],
        ["seed", "4.5"],
        ["baseline_fixed", "on"],
      ]),
    );
    expect(!read.ok && read.errors).toEqual([
      "Give the run a name.",
      "Choose at least one policy to compare.",
      "The one-alias baseline needs an alias.",
      "The seed must be a whole number of at least 0, or empty.",
      "Choose a workload.",
    ]);
  });
});

describe("evaluation sets", () => {
  it("reads one JSON object per line, and reports bad lines by number only", () => {
    expect(
      readItems(
        '{"input": "a", "expected": "x"}\n\n{"input": "b", "expected": {"k": 1}}',
      ),
    ).toEqual({
      ok: true,
      value: [
        { input: "a", expected: "x" },
        { input: "b", expected: { k: 1 } },
      ],
    });
    const bad = readItems(
      'secret text\n{"input": 1, "expected": "x"}\n{"input": "a", "expected": "x", "extra": 1}',
    );
    expect(!bad.ok && bad.errors).toEqual([
      "Line 1 is not JSON.",
      'Line 2 must be an object with "input" (text) and "expected", and nothing else.',
      'Line 3 must be an object with "input" (text) and "expected", and nothing else.',
    ]);
    expect(JSON.stringify(bad)).not.toContain("secret text");
  });

  it("reads a new set", () => {
    const read = readEvaluationSet(
      form([
        ["name", "intents"],
        ["task_class", "classify"],
        ["scoring_method", "exact_match"],
        ["synthetic", "on"],
        ["pass_bar", "0.9"],
        ["min_samples", "20"],
        ["instructions", "One label."],
        ["items", '{"input": "a", "expected": "billing"}'],
      ]),
    );
    expect(read).toEqual({
      ok: true,
      value: {
        name: "intents",
        task_class: "classify",
        scoring_method: "exact_match",
        synthetic: true,
        items: [{ input: "a", expected: "billing" }],
        instructions: "One label.",
        pass_bar: "0.9",
        min_samples: 20,
      },
    });
  });

  it("starts a run only with deployments, a confirmation and a limit", () => {
    expect(readEvaluationRun(form([])).ok).toBe(false);
    expect(
      readEvaluationRun(
        form([
          ["deployment_id", "6f0c1a5e-0000-4000-8000-000000000001"],
          ["confirm_billable", "on"],
          ["max_spend_usd", "0.50"],
        ]),
      ),
    ).toEqual({
      ok: true,
      value: {
        deployment_ids: ["6f0c1a5e-0000-4000-8000-000000000001"],
        confirm_billable: true,
        max_spend_usd: "0.50",
      },
    });
  });
});

describe("readPlayground", () => {
  it("puts the optional system message first", () => {
    const read = readPlayground(
      form([
        ["task_class", "general"],
        ["system", "Be brief."],
        ["message", "Hello"],
        ["max_tokens", "64"],
        ["alias", "mock-fast"],
      ]),
    );
    expect(read).toEqual({
      ok: true,
      value: {
        task_class: "general",
        messages: [
          { role: "system", content: "Be brief." },
          { role: "user", content: "Hello" },
        ],
        stream: false,
        alias: "mock-fast",
        max_tokens: 64,
      },
    });
  });
});

describe("readReport", () => {
  it("accepts the report shape and rejects anything else", () => {
    const summary = {
      samples: 1,
      outcomes: { succeeded: 1 },
      success_rate: "1.0000",
      latency_ms: { p50: 10, p95: 10, samples: 1 },
      ttfb_ms: { p50: null, p95: null, samples: 0 },
      cost: {
        calculated_usd: "0.1",
        upper_bound_usd: "0",
        uncertain: false,
        samples: 1,
        mean_per_success_usd: "0.1",
      },
    };
    const report = {
      label: "simulated",
      policies: [{ key: "p1", summary }],
      snapshot: { deployments: [] },
      caveats: ["Not measurements."],
    };
    expect(readReport(report)).not.toBeNull();
    // Reports stored before live runs were compared have no such part.
    expect(readReport(report)?.comparison).toBeNull();
    const comparison = {
      reference: "p1",
      held_out: { status: "held_out", overlapping_cases_left_out: 0 },
      policies: [],
      calibration: [],
      notes: [],
    };
    expect(readReport({ ...report, comparison })?.comparison).toEqual(
      comparison,
    );
    expect(
      readReport({ ...report, comparison: { ...comparison, policies: [{}] } })
        ?.comparison,
    ).toBeNull();
    expect(readReport({ ...report, policies: [{ key: "p1" }] })).toBeNull();
    expect(readReport(null)).toBeNull();
  });
});
