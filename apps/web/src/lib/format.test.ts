import { describe, expect, it } from "vitest";

import {
  formatDuration,
  formatPrice,
  formatRelative,
  formatTimestamp,
  plural,
  shortId,
} from "@/lib/format";

const NOW = new Date("2026-10-13T09:00:00Z");

describe("formatTimestamp", () => {
  it("is UTC and minute-precise", () => {
    expect(formatTimestamp("2026-10-13T09:05:59.123Z")).toBe(
      "2026-10-13 09:05 UTC",
    );
    expect(formatTimestamp("2026-10-13T11:05:00+02:00")).toBe(
      "2026-10-13 09:05 UTC",
    );
  });

  it("shows a dash for nothing or nonsense", () => {
    expect(formatTimestamp(null)).toBe("—");
    expect(formatTimestamp(undefined)).toBe("—");
    expect(formatTimestamp("not a date")).toBe("—");
  });
});

describe("formatRelative", () => {
  it.each([
    ["2026-10-13T08:59:30Z", "just now"],
    ["2026-10-13T08:55:00Z", "5 minutes ago"],
    ["2026-10-13T08:59:00Z", "1 minute ago"],
    ["2026-10-13T07:00:00Z", "2 hours ago"],
    ["2026-10-11T09:00:00Z", "2 days ago"],
    ["2026-10-13T10:00:00Z", "in 1 hour"],
    ["2026-10-20T09:00:00Z", "in 7 days"],
  ])("%s is %s", (iso, expected) => {
    expect(formatRelative(iso, NOW)).toBe(expected);
  });

  it("shows a dash for nothing", () => {
    expect(formatRelative(null, NOW)).toBe("—");
    expect(formatRelative("nope", NOW)).toBe("—");
  });
});

describe("small helpers", () => {
  it("pluralises", () => {
    expect(plural(1, "key")).toBe("1 key");
    expect(plural(3, "key")).toBe("3 keys");
    expect(plural(2, "policy", "policies")).toBe("2 policies");
  });

  it("shortens identifiers", () => {
    expect(shortId("0f9c1a2b-1111-2222-3333-444455556666")).toBe("0f9c1a2b");
  });

  it("formats prices without trailing zeros", () => {
    expect(formatPrice("0.150000")).toBe("$0.15");
    expect(formatPrice("2.000000")).toBe("$2");
    expect(formatPrice("10")).toBe("$10");
    expect(formatPrice("0.5", "EUR")).toBe("0.5 EUR");
    expect(formatPrice(null)).toBe("—");
  });

  it("formats durations", () => {
    expect(formatDuration(250)).toBe("250 ms");
    expect(formatDuration(1500)).toBe("1.5 s");
    expect(formatDuration(2000)).toBe("2 s");
    expect(formatDuration(undefined)).toBe("—");
  });
});
