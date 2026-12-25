/**
 * Live shadow on the observe-mode page: whether the shadow policy's choices are
 * also called, and what those calls showed.
 */
import {
  approveLiveShadow,
  endLiveShadow,
} from "@/app/console/actions/live-shadow";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { ConfirmAction } from "@/components/client/confirm-action";
import { Provenance } from "@/components/insights";
import { StatTile, Tiles } from "@/components/insights-charts";
import { Facts, Field, Mono, Notice, Panel, Problem } from "@/components/ui";
import {
  durationInterval,
  liveShadowPhase,
  MAX_SHADOW_DAYS,
  MAX_SHADOW_PERCENT,
  points,
  pointsInterval,
  rate,
  rateInterval,
  signedDuration,
  signedUsd,
} from "@/lib/adaptive";
import type {
  LiveShadowReport,
  LiveShadowState,
  PolicyRef,
} from "@/lib/control-api.types";
import { attempt, call, type ConsoleContext } from "@/lib/dal";
import { formatDuration, formatTimestamp, formatUsd } from "@/lib/format";
import { formatCount } from "@/lib/insights";
import { PERMISSIONS } from "@/lib/permissions";

type ProjectContext = ConsoleContext & {
  project: NonNullable<ConsoleContext["project"]>;
};

function name(policy: PolicyRef): string {
  return `${policy.name ?? "deleted policy"} v${policy.version ?? "?"}`;
}

function Approve({ policy, again }: { policy: PolicyRef; again: boolean }) {
  return (
    <ActionForm action={approveLiveShadow} className="form">
      <div className="form-inline">
        <Field label="Share of requests (%)" htmlFor="shadow-percent">
          <input
            id="shadow-percent"
            name="sample_percent"
            type="number"
            min={1}
            max={MAX_SHADOW_PERCENT}
            defaultValue={5}
            required
          />
        </Field>
        <Field
          label="Daily limit (US$)"
          htmlFor="shadow-limit"
          hint="Per UTC day. A call is made only if its upper bound still fits. It also counts against the project's budgets."
        >
          <input
            id="shadow-limit"
            name="daily_limit_usd"
            inputMode="decimal"
            required
            autoComplete="off"
          />
        </Field>
        <Field label="For (days)" htmlFor="shadow-days">
          <input
            id="shadow-days"
            name="expires_in_days"
            type="number"
            min={1}
            max={MAX_SHADOW_DAYS}
            defaultValue={7}
            required
          />
        </Field>
      </div>
      <label className="check">
        <input type="checkbox" name="confirm_billable" />I understand each extra
        call may be billed by its provider
      </label>
      <label className="check">
        <input type="checkbox" name="confirm_content_sharing" />I understand
        copies of application requests are sent to the models {name(policy)}{" "}
        chooses
      </label>
      <div className="btn-row">
        <SubmitButton pendingLabel="Approving…">
          {again ? "Approve again" : `Approve for ${name(policy)}`}
        </SubmitButton>
      </div>
    </ActionForm>
  );
}

export async function LiveShadowPanel({
  context,
}: {
  context: ProjectContext;
}) {
  if (!context.can(PERMISSIONS.policiesRead)) return null;
  const result = await attempt(() =>
    call<LiveShadowState>(
      context.session,
      `/api/v1/projects/${context.project.id}/live-shadow`,
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const state = result.value;
  const phase = liveShadowPhase(state);
  if (phase === "no_policy") return null;
  const canApprove = context.can(PERMISSIONS.shadowRunLive);
  const { approval, shadow_policy: policy } = state;
  return (
    <Panel
      id="live-shadow"
      title="Live shadow"
      description="Observing only estimates. With an approval, the gateway also calls what the shadow policy chose, for a sample of the requests whose routes differ, after the application has its answer. The answer served never changes, and no content is stored."
    >
      {approval && phase === "on" ? (
        <>
          <Notice tone="warn" title={`On for ${name(approval.policy)}`}>
            Extra calls are being made until{" "}
            {formatTimestamp(approval.expires_at)}, or until the shadow policy
            changes.
          </Notice>
          <Facts
            items={[
              ["Share of requests", `${approval.sample_percent}%`],
              [
                "Today (UTC)",
                state.spent_today_usd === null
                  ? `${formatCount(state.calls_today)} calls`
                  : `${formatCount(state.calls_today)} calls, ${formatUsd(state.spent_today_usd)} of ${formatUsd(approval.daily_limit_usd)}`,
              ],
              ["Approved", formatTimestamp(approval.approved_at)],
            ]}
          />
          {canApprove ? (
            <ConfirmAction
              label="End live shadow…"
              confirmLabel="End it"
              prompt="Stop the extra calls? The shadow policy is still observed."
              action={endLiveShadow}
            />
          ) : null}
        </>
      ) : (
        <>
          <p>
            {phase === "expired"
              ? "The last approval has expired. No extra calls are made."
              : "Not approved. No extra calls are made."}
          </p>
          {canApprove && policy ? (
            <Approve policy={policy} again={phase === "expired"} />
          ) : (
            <p className="muted">An owner or administrator can approve it.</p>
          )}
        </>
      )}
    </Panel>
  );
}

export async function LiveShadowResults({
  context,
  since,
}: {
  context: ProjectContext;
  since: string;
}) {
  const result = await attempt(() =>
    call<LiveShadowReport>(
      context.session,
      `/api/v1/projects/${context.project.id}/insights/live-shadow`,
      { query: { since } },
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const report = result.value;
  if (report.sampled === 0 || !report.shadow_policy) return null;
  const { failures, latency, cost, answers } = report;
  return (
    <Panel
      title={`Measured: ${name(report.shadow_policy)} against what was served`}
      description="The same requests, both routes really called. Differences are shadow minus served."
    >
      <Tiles>
        <StatTile
          label="Called"
          value={formatCount(report.called)}
          note={`of ${formatCount(report.sampled)} sampled requests whose routes differed${report.truncated ? ` (the newest ${formatCount(report.sample_limit)})` : ""}`}
        />
        <StatTile
          label="Failure rate"
          value={points(failures.rate_difference)}
          note={`${pointsInterval(failures.rate_difference_interval)}; ${formatCount(failures.served_failed)} served and ${formatCount(failures.shadow_failed)} shadow failed`}
        />
        <StatTile
          label="Latency, median difference"
          value={signedDuration(latency.median_difference_ms)}
          note={`${durationInterval(latency.median_difference_interval)}; medians ${formatDuration(latency.served_median_ms)} served, ${formatDuration(latency.shadow_median_ms)} shadow`}
        />
        <StatTile
          label="Same answer"
          value={rate(answers.agreement)}
          note={
            answers.compared === 0
              ? "No pair to compare: both must succeed without streaming"
              : `${formatCount(answers.matched)} of ${formatCount(answers.compared)}; ${rateInterval(answers.agreement_interval)}`
          }
        />
      </Tiles>
      {cost ? (
        <p>
          Cost of the same {formatCount(cost.pairs)} requests:{" "}
          {formatUsd(cost.served_usd)} served, {formatUsd(cost.shadow_usd)}{" "}
          shadow (<strong>{signedUsd(cost.difference_usd)}</strong>).
          {cost.uncertain_pairs > 0
            ? ` ${formatCount(cost.uncertain_pairs)} of them include an upper bound, so this is uncertain.`
            : ""}{" "}
          The shadow calls themselves cost {formatUsd(cost.spent_usd)}.
        </p>
      ) : null}
      <div className="table-wrap">
        <table className="data">
          <caption>Routes compared</caption>
          <thead>
            <tr>
              <th scope="col">Served</th>
              <th scope="col">Shadow called</th>
              <th scope="col" className="num">
                Requests
              </th>
              <th scope="col" className="num">
                Shadow failed
              </th>
            </tr>
          </thead>
          <tbody>
            {report.routes.map((route) => (
              <tr
                key={`${route.served_alias ?? ""}-${route.shadow_alias ?? ""}`}
              >
                <td>
                  <Mono>{route.served_alias ?? "—"}</Mono>
                </td>
                <td>
                  <Mono>{route.shadow_alias ?? "—"}</Mono>
                </td>
                <td className="num">{formatCount(route.pairs)}</td>
                <td className="num">{formatCount(route.shadow_failed)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {report.skipped.length > 0 ? (
        <p className="muted">
          Not called:{" "}
          {report.skipped
            .map((skip) => `${skip.code} × ${formatCount(skip.count)}`)
            .join(", ")}
          .
        </p>
      ) : null}
      {failures.shadow_codes.length > 0 ? (
        <p className="muted">
          Shadow failures:{" "}
          {failures.shadow_codes
            .map((item) => `${item.code} × ${formatCount(item.count)}`)
            .join(", ")}
          .
        </p>
      ) : null}
      <Provenance>
        <span aria-hidden="true">● </span>Measured. {report.caveats.join(" ")}
      </Provenance>
    </Panel>
  );
}
