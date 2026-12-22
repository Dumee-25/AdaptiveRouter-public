import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Suspense, type ReactNode } from "react";

import {
  Badge,
  Denied,
  Facts,
  Mono,
  Notice,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type {
  AttemptOut,
  CandidateOut,
  DecisionOut,
  MarginOut,
  RequestTrace,
  ShadowDecisionOut,
} from "@/lib/control-api.types";
import { rateInterval } from "@/lib/adaptive";
import { attempt, call, requireConsoleContext } from "@/lib/dal";
import {
  formatDuration,
  formatPrice,
  formatTimestamp,
  formatUsd,
} from "@/lib/format";
import {
  attemptKind,
  attemptOutcome,
  costSource,
  formatCount,
  requestIdOf,
  requestStatus,
  skipReason,
} from "@/lib/insights";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Request trace" };

function dash(value: ReactNode): ReactNode {
  return value === null || value === undefined || value === "" ? "—" : value;
}

function Waterfall({ trace }: { trace: RequestTrace }) {
  const span = Math.max(
    1,
    trace.request.duration_ms ?? 0,
    ...trace.attempts.map((a) => a.offset_ms + (a.duration_ms ?? 0)),
  );
  return (
    <ol
      className="waterfall"
      aria-label="Attempts in order, positioned by when each started"
    >
      {trace.attempts.map((a) => {
        const outcome = attemptOutcome(a.outcome);
        const left = (a.offset_ms / span) * 100;
        const width = a.duration_ms
          ? Math.max(0.5, (a.duration_ms / span) * 100)
          : 0;
        return (
          <li key={a.ordinal}>
            <span className="waterfall-label">
              {a.ordinal}. {attemptKind(a.kind)} <Mono>{a.alias}</Mono>
              <span className="row-sub">
                <span aria-hidden="true">{outcome.symbol}</span> {outcome.text}
                {a.outcome === "skipped" && a.error_type
                  ? `: ${skipReason(a.error_type)}`
                  : a.error_type
                    ? `: ${a.error_type}`
                    : ""}
              </span>
            </span>
            <span className="waterfall-track" aria-hidden="true">
              {a.outcome === "skipped" ? (
                <span className="waterfall-skip" style={{ left: `${left}%` }}>
                  ↷
                </span>
              ) : (
                <span
                  className="waterfall-bar"
                  data-outcome={a.outcome}
                  style={{ left: `${left}%`, width: `${width}%` }}
                />
              )}
            </span>
            <span className="waterfall-time">
              +{formatDuration(a.offset_ms)}
              <span className="row-sub">
                {a.outcome === "skipped"
                  ? "no call"
                  : formatDuration(a.duration_ms)}
              </span>
            </span>
          </li>
        );
      })}
    </ol>
  );
}

function AttemptsTable({
  attempts,
  spend,
}: {
  attempts: AttemptOut[];
  spend: boolean;
}) {
  return (
    <div className="table-wrap">
      <table className="data">
        <caption className="sr-only">Attempts</caption>
        <thead>
          <tr>
            <th scope="col">#</th>
            <th scope="col">Target</th>
            <th scope="col">Outcome</th>
            <th scope="col" className="num">
              First byte
            </th>
            <th scope="col" className="num">
              Duration
            </th>
            <th scope="col">Usage</th>
            {spend ? <th scope="col">Cost</th> : null}
          </tr>
        </thead>
        <tbody>
          {attempts.map((a) => (
            <tr key={a.ordinal}>
              <td>
                {a.ordinal}
                <span className="row-sub">{attemptKind(a.kind)}</span>
              </td>
              <th scope="row">
                <Mono>{a.alias}</Mono>
                <span className="row-sub">
                  {a.provider}
                  {a.deployment
                    ? ` · ${a.deployment.name ?? "deleted deployment"}${a.deployment.model_id ? ` (${a.deployment.model_id})` : ""}`
                    : ""}
                </span>
              </th>
              <td>
                <Badge presentation={attemptOutcome(a.outcome)} />
                <span className="row-sub">
                  {a.outcome === "skipped" && a.error_type
                    ? skipReason(a.error_type)
                    : [
                        a.response_status ? `HTTP ${a.response_status}` : "",
                        a.error_type ?? "",
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                </span>
              </td>
              <td className="num">{formatDuration(a.first_byte_ms)}</td>
              <td className="num">{formatDuration(a.duration_ms)}</td>
              <td>
                {a.usage ? (
                  <>
                    {a.usage.confidence === "upper_bound" ? "≤ " : ""}
                    {formatCount(a.usage.input_tokens ?? 0)} in /{" "}
                    {formatCount(a.usage.output_tokens ?? 0)} out
                    <span className="row-sub">
                      {a.usage.confidence === "reported"
                        ? "Reported by the provider"
                        : "Upper bound: not reported"}
                    </span>
                  </>
                ) : (
                  <span className="muted">
                    {a.usage_status === "none" ? "none used" : "not recorded"}
                  </span>
                )}
              </td>
              {spend ? (
                <td>
                  {a.cost ? (
                    <>
                      {a.cost.uncertain ? "≤ " : ""}
                      {formatUsd(a.cost.amount_usd)}
                      <span className="row-sub">
                        {costSource(a.cost.source, a.cost.uncertain)}
                      </span>
                      {a.cost.rate_card ? (
                        <span className="row-sub">
                          Rate card{" "}
                          {formatPrice(a.cost.rate_card.input_per_million)} in /{" "}
                          {formatPrice(a.cost.rate_card.output_per_million)} out
                          per million
                          {a.cost.rate_card.source
                            ? ` (${a.cost.rate_card.source}${a.cost.rate_card.verified ? ", verified" : ", not verified"})`
                            : ""}
                        </span>
                      ) : null}
                    </>
                  ) : (
                    <span className="muted">
                      {a.outcome === "skipped"
                        ? "no call"
                        : a.usage
                          ? "no rate card"
                          : "none"}
                    </span>
                  )}
                </td>
              ) : null}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Candidates({
  candidates,
  selected,
}: {
  candidates: CandidateOut[];
  selected: string | null | undefined;
}) {
  if (candidates.length === 0)
    return <p className="muted">No candidates were recorded.</p>;
  return (
    <div className="table-wrap">
      <table className="data">
        <caption className="sr-only">Candidates the router evaluated</caption>
        <thead>
          <tr>
            <th scope="col">Alias</th>
            <th scope="col">Eligible</th>
            <th scope="col" className="num">
              Est. cost
            </th>
            <th scope="col" className="num">
              Predicted latency
            </th>
            <th scope="col" className="num">
              Reliability
            </th>
            <th scope="col">Quality</th>
            <th scope="col" className="num">
              Score
            </th>
          </tr>
        </thead>
        <tbody>
          {candidates.map((c) => (
            <tr key={c.deployment}>
              <th scope="row">
                <Mono>{c.deployment}</Mono>
                {c.deployment === selected ? (
                  <span className="row-sub">◆ selected</span>
                ) : null}
                {c.provider ? (
                  <span className="row-sub">{c.provider}</span>
                ) : null}
              </th>
              <td>
                {c.eligible ? (
                  <Badge
                    presentation={{ tone: "ok", symbol: "✓", text: "Eligible" }}
                  />
                ) : (
                  <Badge
                    presentation={{
                      tone: "neutral",
                      symbol: "×",
                      text: "Excluded",
                    }}
                  />
                )}
                {(c.reasons ?? []).length > 0 ? (
                  <span className="row-sub">
                    {(c.reasons ?? []).join(", ")}
                  </span>
                ) : null}
                {(c.warnings ?? []).length > 0 ? (
                  <span className="row-sub">
                    ! {(c.warnings ?? []).join(", ")}
                  </span>
                ) : null}
              </td>
              <td className="num">
                {c.estimated_cost_usd ? formatUsd(c.estimated_cost_usd) : "—"}
                {c.price ? (
                  <span className="row-sub">
                    {c.price.verified
                      ? "verified price"
                      : `${c.price.source ?? "price"}, not verified`}
                  </span>
                ) : null}
              </td>
              <td className="num">{formatDuration(c.predicted_latency_ms)}</td>
              <td className="num">{c.reliability ?? "—"}</td>
              <td>
                {c.quality ? `${c.quality.value ?? "—"}` : "—"}
                {c.quality?.interval ? (
                  <span className="row-sub">
                    {c.quality.samples} items;{" "}
                    {rateInterval(c.quality.interval)}
                  </span>
                ) : null}
                {c.quality?.source ? (
                  <span className="row-sub">{c.quality.source}</span>
                ) : null}
              </td>
              <td className="num">{c.score ?? "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Margin({ margin }: { margin: MarginOut | null | undefined }) {
  if (!margin)
    return (
      <p className="muted">
        No runner-up: there was nothing to compare against.
      </p>
    );
  const flips = margin.flip_conditions ?? [];
  return (
    <>
      <Facts
        items={[
          ["Runner-up", <Mono key="r">{margin.runner_up_deployment}</Mono>],
          ["Score margin", dash(margin.score_margin)],
          [
            "Compared",
            margin.compared ? (
              <Mono key="c">{JSON.stringify(margin.compared)}</Mono>
            ) : (
              "—"
            ),
          ],
        ]}
      />
      {margin.quality_intervals_overlap ? (
        <p className="muted">
          The two candidates&apos; quality intervals overlap: the evidence is
          too thin to say which of them answers better.
        </p>
      ) : null}
      {flips.length > 0 ? (
        <>
          <p className="muted">
            What the runner-up would need, on one objective alone, to tie:
          </p>
          <ul className="plain-list">
            {flips.map((flip) => (
              <li key={flip.objective}>
                <Mono>{flip.objective}</Mono>:{" "}
                {flip.achievable ? (
                  flip.runner_up_needs ? (
                    <Mono>{JSON.stringify(flip.runner_up_needs)}</Mono>
                  ) : (
                    "achievable"
                  )
                ) : (
                  `not achievable${flip.reason ? ` (${flip.reason})` : ""}`
                )}
              </li>
            ))}
          </ul>
        </>
      ) : null}
    </>
  );
}

function Decision({ decision }: { decision: DecisionOut }) {
  return (
    <>
      <Facts
        items={[
          [
            "Policy",
            decision.policy
              ? `${decision.policy.name ?? "deleted policy"} v${decision.policy.version ?? "?"}`
              : "—",
          ],
          ["Strategy", <Mono key="s">{decision.strategy}</Mono>],
          [
            "Selected",
            decision.selected_alias ? (
              <Mono key="a">{decision.selected_alias}</Mono>
            ) : (
              "nothing eligible"
            ),
          ],
          ["Why", <Mono key="w">{decision.selection_reason}</Mono>],
          ["Score", dash(decision.selected_score)],
          [
            "Input tokens (estimate)",
            decision.input_tokens
              ? `${dash(decision.input_tokens.tokens)} (${decision.input_tokens.source ?? "?"})`
              : "—",
          ],
          [
            "Fallback order",
            decision.ranking.length > 0 ? decision.ranking.join(" → ") : "—",
          ],
          [
            "Budget left at decision",
            decision.budget_remaining_usd
              ? formatUsd(decision.budget_remaining_usd)
              : "no hard budget",
          ],
          ["Evaluated in", `${decision.evaluation_ms} ms`],
          ["Explanation schema", `v${decision.schema_version}`],
        ]}
      />
      {decision.quality_weight_disabled ? (
        <Notice tone="warn">
          The quality weight was disabled for this decision: no candidate had a
          quality score.
        </Notice>
      ) : null}
      <h3 className="subhead">Candidates</h3>
      <p className="muted">
        Estimates are the router&apos;s, as of decision time; they are not
        measurements.
      </p>
      <Candidates
        candidates={decision.candidates}
        selected={decision.selected_alias}
      />
      <h3 className="subhead">Decision margin</h3>
      <p className="muted">
        The gap to the runner-up. It is not a confidence or a probability.
      </p>
      <Margin margin={decision.margin} />
    </>
  );
}

function Shadow({ shadow }: { shadow: ShadowDecisionOut }) {
  return (
    <>
      <Facts
        items={[
          [
            "Shadow policy",
            shadow.policy
              ? `${shadow.policy.name ?? "deleted policy"} v${shadow.policy.version ?? "?"}`
              : "—",
          ],
          [
            "Would have selected",
            shadow.would_select_alias ? (
              <Mono key="w">{shadow.would_select_alias}</Mono>
            ) : (
              "nothing eligible"
            ),
          ],
          [
            "Serving policy selected",
            shadow.served_alias ? (
              <Mono key="s">{shadow.served_alias}</Mono>
            ) : (
              "—"
            ),
          ],
          [
            "Agreement",
            <Badge
              key="g"
              presentation={
                shadow.agrees
                  ? { tone: "ok", symbol: "=", text: "Same choice" }
                  : { tone: "neutral", symbol: "≠", text: "Different choice" }
              }
            />,
          ],
          [
            "Estimated cost (shadow route)",
            shadow.estimated_cost_usd
              ? `${formatUsd(shadow.estimated_cost_usd)} (estimate)`
              : "—",
          ],
          [
            "Predicted latency (shadow route)",
            shadow.predicted_latency_ms
              ? `${formatDuration(shadow.predicted_latency_ms)} (estimate)`
              : "—",
          ],
        ]}
      />
      <p className="muted">
        The shadow route was never executed: these are estimates, not measured
        results.
      </p>
      <Candidates
        candidates={shadow.candidates}
        selected={shadow.would_select_alias}
      />
    </>
  );
}

async function Trace({
  params,
}: {
  params: PageProps<"/console/insights/requests/[id]">["params"];
}) {
  const { id } = await params;
  const context = await requireConsoleContext();
  if (!context.can(PERMISSIONS.tracesRead))
    return <Denied what="see request traces" />;
  const requestId = requestIdOf(id);
  if (!requestId) notFound();

  const result = await attempt(() =>
    call<RequestTrace>(context.session, `/api/v1/requests/${requestId}`),
  );
  if (!result.ok) {
    if (result.error.status === 404) notFound();
    return <Problem error={result.error} />;
  }
  const trace = result.value;
  const r = trace.request;

  return (
    <>
      <Panel title="Request">
        <Facts
          items={[
            [
              "Status",
              <Badge key="s" presentation={requestStatus(r.status)} />,
            ],
            [
              "Error code",
              r.error_code ? <Mono key="e">{r.error_code}</Mono> : "none",
            ],
            ["Started", formatTimestamp(r.started_at)],
            ["Duration", formatDuration(r.duration_ms)],
            ["Project", r.project.name ?? "deleted project"],
            ["Task class", <Mono key="t">{r.task_class}</Mono>],
            ["Model asked for", <Mono key="m">{r.requested_model}</Mono>],
            ["Streamed", r.streamed ? "yes" : "no"],
            [
              "Served by",
              r.served_alias ? (
                <Mono key="a">{r.served_alias}</Mono>
              ) : (
                "nothing served"
              ),
            ],
            ["Provider", dash(r.served_provider)],
            ...(r.canary
              ? ([
                  [
                    "Canary",
                    r.canary.arm === "candidate"
                      ? "decided by the candidate version"
                      : "decided by the active version",
                  ],
                ] as const)
              : []),
            ["Route id", <Mono key="r">{r.route_id}</Mono>],
            ...(trace.keys_visible
              ? ([
                  [
                    "API key",
                    r.key
                      ? `${r.key.name ?? "deleted key"}${r.key.prefix ? ` (${r.key.prefix}…)` : ""}`
                      : "not recorded",
                  ],
                ] as const)
              : []),
            ...(trace.spend_visible
              ? ([
                  [
                    "Cost",
                    r.cost_usd
                      ? `${r.cost_uncertain ? "≤ " : ""}${formatUsd(r.cost_usd)}${r.cost_uncertain ? " (uncertain: includes an upper bound)" : ""}`
                      : "none recorded",
                  ],
                ] as const)
              : []),
          ]}
        />
        <p className="muted">
          Metadata only: no prompt or response content is stored, so none is
          shown.
        </p>
      </Panel>

      <Panel
        title="Attempts"
        description={`${r.attempts_sent} upstream call${r.attempts_sent === 1 ? "" : "s"}${r.fallbacks ? `, ${r.fallbacks} fallback` : ""}${r.retries ? `, ${r.retries} retry` : ""}${r.skipped ? `, ${r.skipped} skipped` : ""}. Times are measured by the gateway from the request's start.`}
      >
        {trace.attempts.length === 0 ? (
          <p className="muted">
            No attempt was recorded: the request did not reach an upstream.
          </p>
        ) : (
          <>
            <Waterfall trace={trace} />
            <AttemptsTable
              attempts={trace.attempts}
              spend={trace.spend_visible}
            />
          </>
        )}
        {trace.spend_visible && trace.reservations.length > 0 ? (
          <>
            <h3 className="subhead">Budget reservations</h3>
            <ul className="plain-list">
              {trace.reservations.map((hold) => (
                <li key={`${hold.attempt_ordinal}-${hold.created_at}`}>
                  Attempt {hold.attempt_ordinal}: held{" "}
                  {formatUsd(hold.reserved_usd)},{" "}
                  {hold.state === "settled"
                    ? `settled at ${formatUsd(hold.settled_usd)}`
                    : hold.state === "expired"
                      ? "expired before settling (the hold was charged to the budget)"
                      : "still held"}
                </li>
              ))}
            </ul>
          </>
        ) : null}
      </Panel>

      <Panel
        title="Routing decision"
        description="What the router saw and why it chose, as recorded when it decided."
      >
        {trace.decision ? (
          <Decision decision={trace.decision} />
        ) : trace.request.origin === "shadow" ? (
          <Notice tone="neutral" title="A live shadow call">
            The gateway made this call beside a served request, to the
            deployment the shadow policy chose for it. The served request holds
            the decisions.
          </Notice>
        ) : trace.request.origin === "lab" ? (
          <Notice tone="neutral" title="Made by Tenax Lab">
            Tenax Lab made this call, so no routing decision is stored with it.
            A benchmark or evaluation run keeps its decisions with the run, and
            a playground call names its deployment, so it has none.
          </Notice>
        ) : (
          <Notice tone="warn" title="Not recorded">
            A decision is written together with its request, so this is an older
            request whose decision was dropped under load, or a fault worth
            investigating. The request and its attempts above are recorded.
          </Notice>
        )}
      </Panel>

      {trace.shadow ? (
        <Panel
          title="Observe mode"
          description="What the project's shadow policy would have chosen for this request."
        >
          <Shadow shadow={trace.shadow} />
        </Panel>
      ) : null}

      <p>
        <Link href="/console/insights/requests">← All requests</Link>
      </p>
    </>
  );
}

export default function TracePage({
  params,
}: PageProps<"/console/insights/requests/[id]">) {
  return (
    <>
      <PageHeader
        title="Request trace"
        description="One request, from decision to the last attempt."
      />
      <Suspense fallback={<TableSkeleton rows={8} />}>
        <Trace params={params} />
      </Suspense>
    </>
  );
}
