/**
 * Tenax Lab's comparisons, rendered on the server like the Insights charts: no
 * chart library and no client script, the `--viz-*` palette, a legend whenever
 * there are two series, and the same numbers in a table beside every chart.
 *
 * Each chart compares the policies of one run. The run's label (simulated,
 * replayed, live measured) is part of every chart's caption, so a chart copied
 * out of the page still says how its numbers were obtained.
 */
import type { ReactNode } from "react";

import { Legend } from "@/components/insights-charts";
import { Badge } from "@/components/ui";
import { formatDuration } from "@/lib/format";
import { kindLabel, runStatus } from "@/lib/lab";

export function KindBadge({ kind }: { kind: string }) {
  return <Badge presentation={kindLabel(kind)} />;
}

export function RunStatusBadge({ status }: { status: string }) {
  return <Badge presentation={runStatus(status)} />;
}

export interface Bar {
  key: string;
  label: string;
  detail?: string | null;
  /** null: no samples, drawn as "no data" rather than as zero. */
  value: number | null;
  text: string;
}

function Caption({ children }: { children: ReactNode }) {
  return <figcaption className="muted">{children}</figcaption>;
}

/** One measure per policy as horizontal bars, from zero. */
export function MetricBars({
  bars,
  caption,
  max,
}: {
  bars: readonly Bar[];
  caption: ReactNode;
  /** The scale's end; the largest value when omitted. */
  max?: number;
}) {
  const end = max ?? Math.max(0, ...bars.map((bar) => bar.value ?? 0));
  return (
    <figure className="chart">
      <Caption>{caption}</Caption>
      <ul className="hbars">
        {bars.map((bar) => {
          const width =
            bar.value !== null && end > 0 ? (bar.value / end) * 100 : 0;
          return (
            <li key={bar.key} title={`${bar.label}: ${bar.text}`}>
              <span className="hbar-label">
                {bar.label}
                {bar.detail ? (
                  <span className="row-sub">{bar.detail}</span>
                ) : null}
              </span>
              <span className="hbar-track" aria-hidden="true">
                {width > 0 ? (
                  <span
                    className="hbar-seg"
                    data-series="series-1"
                    data-end="true"
                    style={{ width: `${width}%` }}
                  />
                ) : null}
              </span>
              <span className="hbar-value">{bar.text}</span>
            </li>
          );
        })}
      </ul>
    </figure>
  );
}

export interface LatencyBar {
  key: string;
  label: string;
  p50: number | null;
  p95: number | null;
  samples: number;
}

/** Median and 95th percentile per policy: two series, so a legend. */
export function LatencyBars({
  bars,
  caption,
}: {
  bars: readonly LatencyBar[];
  caption: ReactNode;
}) {
  const end = Math.max(0, ...bars.map((bar) => bar.p95 ?? bar.p50 ?? 0));
  const width = (value: number | null) =>
    value !== null && end > 0 ? (value / end) * 100 : 0;
  return (
    <figure className="chart">
      <Caption>{caption}</Caption>
      <Legend
        items={[
          { key: "series-1", label: "p50 (median)", mark: "box" },
          { key: "series-2", label: "p95", mark: "box" },
        ]}
      />
      <ul className="hbars">
        {bars.map((bar) => (
          <li
            key={bar.key}
            title={`${bar.label}: p50 ${formatDuration(bar.p50)}, p95 ${formatDuration(bar.p95)}, ${bar.samples} samples`}
          >
            <span className="hbar-label">{bar.label}</span>
            <span className="hbar-pair" aria-hidden="true">
              {(["p50", "p95"] as const).map((which, index) => (
                <span key={which} className="hbar-track">
                  {width(bar[which]) > 0 ? (
                    <span
                      className="hbar-seg"
                      data-series={`series-${index + 1}`}
                      data-end="true"
                      style={{ width: `${width(bar[which])}%` }}
                    />
                  ) : null}
                </span>
              ))}
            </span>
            <span className="hbar-value">
              {bar.samples === 0
                ? "no data"
                : `${formatDuration(bar.p50)} · ${formatDuration(bar.p95)}`}
            </span>
          </li>
        ))}
      </ul>
    </figure>
  );
}
