/**
 * Charts for Insights, rendered on the server as SVG and HTML. No chart library,
 * no client JavaScript: hover text is the marks' own `<title>`, and every chart
 * sits next to a table of the same numbers (the accessible view).
 *
 * Marks follow one spec: columns at most 24px wide with a 4px rounded data end and
 * a square baseline, a 2px surface gap between stacked segments, 2px lines,
 * markers of radius 4 with a surface ring, solid hairline grid. Identity is never
 * colour alone: legends carry a symbol and words, and statuses keep their symbols.
 */
import type { ReactNode } from "react";

import { formatDuration, formatUsd } from "@/lib/format";
import {
  amount,
  bucketLabel,
  formatCount,
  niceMax,
  outcomesOf,
  ticks,
} from "@/lib/insights";

const WIDTH = 720;
const HEIGHT = 220;
const PAD = { top: 12, right: 12, bottom: 26, left: 52 };
const PLOT_W = WIDTH - PAD.left - PAD.right;
const PLOT_H = HEIGHT - PAD.top - PAD.bottom;
const GAP = 2;
const RADIUS = 4;

/** A column from the baseline: square at the bottom, rounded at its data end. */
function columnPath(
  x: number,
  y: number,
  w: number,
  h: number,
  round: boolean,
): string {
  const r = round ? Math.min(RADIUS, w / 2, h) : 0;
  const bottom = y + h;
  return [
    `M${x},${bottom}`,
    `V${y + r}`,
    r ? `Q${x},${y} ${x + r},${y}` : "",
    `H${x + w - r}`,
    r ? `Q${x + w},${y} ${x + w},${y + r}` : "",
    `V${bottom}`,
    "Z",
  ].join(" ");
}

export function Legend({
  items,
}: {
  items: ReadonlyArray<{
    key: string;
    label: string;
    symbol?: string;
    mark: "box" | "line";
  }>;
}) {
  return (
    <ul className="legend">
      {items.map((item) => (
        <li key={item.key}>
          <span
            className="legend-key"
            data-series={item.key}
            data-mark={item.mark}
            aria-hidden="true"
          />
          {item.symbol ? <span aria-hidden="true">{item.symbol} </span> : null}
          {item.label}
        </li>
      ))}
    </ul>
  );
}

function YAxis({
  max,
  format,
}: {
  max: number;
  format: (value: number) => string;
}) {
  return (
    <g className="axis">
      {ticks(max).map((value) => {
        const y = PAD.top + PLOT_H - (value / max) * PLOT_H;
        return (
          <g key={value}>
            <line
              className="grid"
              x1={PAD.left}
              x2={WIDTH - PAD.right}
              y1={y}
              y2={y}
            />
            <text x={PAD.left - 6} y={y} dy="0.32em" textAnchor="end">
              {format(value)}
            </text>
          </g>
        );
      })}
    </g>
  );
}

function XLabels({
  starts,
  bucket,
  slot,
}: {
  starts: string[];
  bucket: "hour" | "day";
  slot: number;
}) {
  const every = Math.max(1, Math.ceil(starts.length / 8));
  return (
    <g className="axis">
      {starts.map((start, index) =>
        index % every === 0 ? (
          <text
            key={start}
            x={PAD.left + slot * index + slot / 2}
            y={HEIGHT - 8}
            textAnchor="middle"
          >
            {bucketLabel(start, bucket)}
          </text>
        ) : null,
      )}
    </g>
  );
}

interface VolumePoint {
  bucket_start: string;
  requests: number;
  by_status: Record<string, number>;
}

/** Requests per bucket, stacked by how they ended. */
export function VolumeChart({
  series,
  bucket,
  title,
}: {
  series: readonly VolumePoint[];
  bucket: "hour" | "day";
  title: string;
}) {
  const max = niceMax(Math.max(0, ...series.map((point) => point.requests)));
  const slot = PLOT_W / Math.max(1, series.length);
  const width = Math.max(2, Math.min(24, slot * 0.7));
  const total = series.reduce((sum, point) => sum + point.requests, 0);
  return (
    <figure className="chart">
      <Legend
        items={[
          { key: "good", label: "Succeeded", symbol: "✓", mark: "box" },
          {
            key: "critical",
            label: "Did not succeed",
            symbol: "×",
            mark: "box",
          },
          { key: "neutral", label: "In progress", symbol: "…", mark: "box" },
        ]}
      />
      <svg
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        role="img"
        aria-label={`${title}: ${formatCount(total)} requests in ${series.length} ${bucket === "hour" ? "hourly" : "daily"} buckets. The table below lists every bucket.`}
      >
        <YAxis max={max} format={formatCount} />
        <line
          className="baseline"
          x1={PAD.left}
          x2={WIDTH - PAD.right}
          y1={PAD.top + PLOT_H}
          y2={PAD.top + PLOT_H}
        />
        {series.map((point, index) => {
          const outcomes = outcomesOf(point.by_status);
          const parts = [
            ["good", outcomes.succeeded],
            ["critical", outcomes.notSucceeded],
            ["neutral", outcomes.inProgress],
          ] as const;
          const x = PAD.left + slot * index + (slot - width) / 2;
          let top = PAD.top + PLOT_H;
          const drawn = parts.filter(([, count]) => count > 0);
          return (
            <g key={point.bucket_start}>
              <title>
                {`${bucketLabel(point.bucket_start, bucket)} UTC: ${point.requests} requests (${outcomes.succeeded} succeeded, ${outcomes.notSucceeded} did not, ${outcomes.inProgress} in progress)`}
              </title>
              <rect
                className="hit"
                x={PAD.left + slot * index}
                y={PAD.top}
                width={slot}
                height={PLOT_H}
              />
              {drawn.map(([key, count], part) => {
                const h = (count / max) * PLOT_H;
                const gap = part === 0 ? 0 : GAP;
                const height = Math.max(1, h - gap);
                top -= h;
                return (
                  <path
                    key={key}
                    className="mark"
                    data-series={key}
                    d={columnPath(
                      x,
                      top,
                      width,
                      height,
                      part === drawn.length - 1,
                    )}
                  />
                );
              })}
            </g>
          );
        })}
        <XLabels
          starts={series.map((p) => p.bucket_start)}
          bucket={bucket}
          slot={slot}
        />
      </svg>
    </figure>
  );
}

interface LatencyPointLike {
  bucket_start: string;
  request_duration: {
    samples: number;
    p50_ms: number | null;
    p95_ms: number | null;
  };
}

/** p50 and p95 of succeeded requests' duration per bucket. Buckets without samples leave a gap. */
export function LatencyChart({
  series,
  bucket,
  title,
}: {
  series: readonly LatencyPointLike[];
  bucket: "hour" | "day";
  title: string;
}) {
  const values = series.flatMap((p) => [
    p.request_duration.p50_ms ?? 0,
    p.request_duration.p95_ms ?? 0,
  ]);
  const max = niceMax(Math.max(0, ...values));
  const slot = PLOT_W / Math.max(1, series.length);
  const at = (index: number, value: number) => ({
    x: PAD.left + slot * index + slot / 2,
    y: PAD.top + PLOT_H - (value / max) * PLOT_H,
  });

  function line(pick: (p: LatencyPointLike) => number | null): string {
    let path = "";
    let open = false;
    series.forEach((point, index) => {
      const value = pick(point);
      if (value === null) {
        open = false;
        return;
      }
      const { x, y } = at(index, value);
      path += `${open ? "L" : "M"}${x},${y} `;
      open = true;
    });
    return path.trim();
  }

  const lines = [
    ["series-2", "p95", (p: LatencyPointLike) => p.request_duration.p95_ms],
    ["series-1", "p50", (p: LatencyPointLike) => p.request_duration.p50_ms],
  ] as const;
  const measured = series.some((p) => p.request_duration.samples > 0);
  return (
    <figure className="chart">
      <Legend
        items={[
          { key: "series-1", label: "p50 (median)", mark: "line" },
          { key: "series-2", label: "p95", mark: "line" },
        ]}
      />
      <svg
        viewBox={`0 0 ${WIDTH} ${HEIGHT}`}
        role="img"
        aria-label={`${title}. ${measured ? "The table below lists every bucket." : "No succeeded requests in this window."}`}
      >
        <YAxis max={max} format={(v) => formatDuration(v)} />
        <line
          className="baseline"
          x1={PAD.left}
          x2={WIDTH - PAD.right}
          y1={PAD.top + PLOT_H}
          y2={PAD.top + PLOT_H}
        />
        {lines.map(([key, , pick]) => (
          <path key={key} className="line" data-series={key} d={line(pick)} />
        ))}
        {lines.map(([key, , pick]) =>
          series.map((point, index) => {
            const value = pick(point);
            if (value === null) return null;
            const { x, y } = at(index, value);
            return (
              <circle
                key={`${key}-${point.bucket_start}`}
                className="dot"
                data-series={key}
                cx={x}
                cy={y}
                r={4}
              />
            );
          }),
        )}
        {series.map((point, index) => (
          <rect
            key={point.bucket_start}
            className="hit"
            x={PAD.left + slot * index}
            y={PAD.top}
            width={slot}
            height={PLOT_H}
          >
            <title>
              {point.request_duration.samples === 0
                ? `${bucketLabel(point.bucket_start, bucket)} UTC: no succeeded requests`
                : `${bucketLabel(point.bucket_start, bucket)} UTC: p50 ${formatDuration(point.request_duration.p50_ms)}, p95 ${formatDuration(point.request_duration.p95_ms)} over ${point.request_duration.samples} requests`}
            </title>
          </rect>
        ))}
        <XLabels
          starts={series.map((p) => p.bucket_start)}
          bucket={bucket}
          slot={slot}
        />
      </svg>
    </figure>
  );
}

export interface SpendRow {
  key: string;
  label: string;
  detail?: string | null;
  calculated: string;
  upperBound: string;
  total: string;
}

/** Spend per group as horizontal bars: calculated cost, then the uncertain upper bound. */
export function SpendBars({ rows }: { rows: readonly SpendRow[] }) {
  const max = Math.max(0, ...rows.map((row) => amount(row.total)));
  return (
    <figure className="chart">
      <Legend
        items={[
          {
            key: "series-1",
            label: "Calculated from reported usage",
            mark: "box",
          },
          {
            key: "series-2",
            label: "Upper bound (uncertain)",
            symbol: "≤",
            mark: "box",
          },
        ]}
      />
      <ul className="hbars">
        {rows.map((row) => {
          const calculated = max > 0 ? (amount(row.calculated) / max) * 100 : 0;
          const upper = max > 0 ? (amount(row.upperBound) / max) * 100 : 0;
          const uncertain = amount(row.upperBound) > 0;
          return (
            <li
              key={row.key}
              title={`${row.label}: ${formatUsd(row.total)} (${formatUsd(row.calculated)} calculated, ${formatUsd(row.upperBound)} upper bound)`}
            >
              <span className="hbar-label">
                {row.label}
                {row.detail ? (
                  <span className="row-sub">{row.detail}</span>
                ) : null}
              </span>
              <span className="hbar-track" aria-hidden="true">
                {calculated > 0 ? (
                  <span
                    className="hbar-seg"
                    data-series="series-1"
                    data-end={uncertain ? undefined : "true"}
                    style={{ width: `${calculated}%` }}
                  />
                ) : null}
                {upper > 0 ? (
                  <span
                    className="hbar-seg"
                    data-series="series-2"
                    data-end="true"
                    style={{ width: `${upper}%` }}
                  />
                ) : null}
              </span>
              <span className="hbar-value">
                {uncertain ? "≤ " : ""}
                {formatUsd(row.total)}
              </span>
            </li>
          );
        })}
      </ul>
    </figure>
  );
}

export function StatTile({
  label,
  value,
  note,
}: {
  label: string;
  value: ReactNode;
  note?: ReactNode;
}) {
  return (
    <div className="tile">
      <p className="tile-label">{label}</p>
      <p className="tile-value">{value}</p>
      {note ? <p className="tile-note">{note}</p> : null}
    </div>
  );
}

export function Tiles({ children }: { children: ReactNode }) {
  return <div className="tiles">{children}</div>;
}
