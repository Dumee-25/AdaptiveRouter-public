/**
 * A policy's canary: start one, see how the arms compare, end it.
 *
 * Shown on the policy page. The numbers are the control API's own comparison,
 * the one its guardrails act on.
 */
import {
  changeCanary,
  promoteCanary,
  startCanary,
  stopCanary,
} from "@/app/console/actions/canaries";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { ConfirmAction } from "@/components/client/confirm-action";
import { LiveRefresh } from "@/components/client/live-refresh";
import { Badge, Facts, Field, Notice, Panel, Problem } from "@/components/ui";
import {
  canaryReason,
  canaryServing,
  canaryState,
  canaryStatus,
  MAX_CANARY_PERCENT,
  points,
  pointsInterval,
  rate,
  rateInterval,
} from "@/lib/adaptive";
import type {
  ArmReport,
  CanaryDetail,
  CanaryList,
  CanaryOut,
  Comparison,
  PolicyOut,
} from "@/lib/control-api.types";
import { attempt, call, currentTime, type ConsoleContext } from "@/lib/dal";
import {
  formatDuration,
  formatRelative,
  formatTimestamp,
  formatUsd,
} from "@/lib/format";
import { formatCount } from "@/lib/insights";
import { PERMISSIONS } from "@/lib/permissions";

const LISTED = 10;

function Arms({
  canary,
  comparison,
  spend,
}: {
  canary: CanaryOut;
  comparison: Comparison;
  spend: boolean;
}) {
  const arms: Array<[string, ArmReport]> = [
    [`Active v${canary.baseline_version}`, comparison.baseline],
    [`Candidate v${canary.candidate_version}`, comparison.candidate],
  ];
  const limits = canary.guardrails;
  return (
    <>
      <div className="table-wrap">
        <table className="data">
          <caption>
            Requests since {formatTimestamp(comparison.stage_started_at)}, by
            the version that decided them. Failures include refusals.
          </caption>
          <thead>
            <tr>
              <th scope="col">Version</th>
              <th scope="col" className="num">
                Finished
              </th>
              <th scope="col" className="num">
                Failed
              </th>
              <th scope="col" className="num">
                Latency p50 / p95
              </th>
              {spend ? (
                <th scope="col" className="num">
                  Mean cost
                </th>
              ) : null}
            </tr>
          </thead>
          <tbody>
            {arms.map(([label, arm]) => (
              <tr key={label}>
                <th scope="row">{label}</th>
                <td className="num">
                  {formatCount(arm.finished)}
                  {arm.in_progress + arm.cancelled > 0 ? (
                    <span className="row-sub">
                      and {formatCount(arm.in_progress)} in progress,{" "}
                      {formatCount(arm.cancelled)} cancelled
                    </span>
                  ) : null}
                </td>
                <td className="num">
                  {formatCount(arm.failed)} ({rate(arm.failure_rate)})
                  <span className="row-sub">
                    {arm.finished > 0
                      ? rateInterval(arm.failure_rate_interval)
                      : "no requests yet"}
                  </span>
                  {Object.entries(arm.failures_by_code).map(([code, count]) => (
                    <span className="row-sub" key={code}>
                      {code} × {count}
                    </span>
                  ))}
                </td>
                <td className="num">
                  {formatDuration(arm.latency_p50_ms)} /{" "}
                  {formatDuration(arm.latency_p95_ms)}
                  <span className="row-sub">
                    {formatCount(arm.latency_samples)} samples
                  </span>
                </td>
                {spend ? (
                  <td className="num">
                    {arm.uncertain_costs > 0 ? "≤ " : ""}
                    {formatUsd(arm.mean_cost_usd)}
                    {arm.uncertain_costs > 0 ? (
                      <span className="row-sub">
                        {formatCount(arm.uncertain_costs)} uncertain
                      </span>
                    ) : null}
                  </td>
                ) : null}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <Facts
        items={[
          [
            "Guardrails",
            <Badge key="s" presentation={canaryState(comparison.state)} />,
          ],
          [
            "Failure rate, candidate minus active",
            `${points(comparison.failure_rate_difference)} (${pointsInterval(comparison.failure_rate_difference_interval)}); allowed ${points(Number(limits.max_failure_rate_increase))}`,
          ],
          [
            "Latency limit",
            limits.max_latency_p95_ratio === null
              ? "not judged"
              : `${limits.max_latency_p95_ratio} × the active version's p95${comparison.latency_limit_ms === null ? "" : ` (${formatDuration(comparison.latency_limit_ms)})`}`,
          ],
          [
            "Cost limit",
            limits.max_mean_cost_ratio === null
              ? "not judged"
              : `${limits.max_mean_cost_ratio} × the active version's mean cost${comparison.mean_cost_ratio === null ? "" : ` (now ${comparison.mean_cost_ratio.toFixed(2)} ×)`}`,
          ],
          ["Needed per version", `${limits.min_samples} finished requests`],
        ]}
      />
      {comparison.breaches.length > 0 ? (
        <Notice tone="bad" title="Guardrail breached">
          {comparison.breaches.map(canaryReason).join("; ")}.
        </Notice>
      ) : null}
      <p className="muted">
        This compares failures, latency and cost on real requests. It says
        nothing about answer quality: compare that in the Lab.
      </p>
    </>
  );
}

function StartForm({ policy }: { policy: PolicyOut }) {
  const candidates = policy.versions.filter((v) => !v.active);
  return (
    <ActionForm
      action={startCanary.bind(null, policy.name)}
      className="form form-inline"
    >
      <Field label="Try version" htmlFor="canary-version">
        <select id="canary-version" name="candidate_version">
          {candidates.map((v) => (
            <option key={v.version} value={v.version}>
              v{v.version}
            </option>
          ))}
        </select>
      </Field>
      <Field label="Share of requests (%)" htmlFor="canary-percent">
        <input
          id="canary-percent"
          name="percent"
          type="number"
          min={1}
          max={MAX_CANARY_PERCENT}
          defaultValue={5}
          required
        />
      </Field>
      <Field
        label="Requests needed per version"
        htmlFor="canary-samples"
        hint="Before latency and cost are judged, and before promoting."
      >
        <input
          id="canary-samples"
          name="min_samples"
          type="number"
          min={10}
          max={10000}
          defaultValue={50}
          required
        />
      </Field>
      <Field
        label="Allowed failure increase (points)"
        htmlFor="canary-failures"
      >
        <input
          id="canary-failures"
          name="max_failure_increase"
          inputMode="decimal"
          defaultValue="2"
          required
          autoComplete="off"
        />
      </Field>
      <Field
        label="Latency limit (× p95)"
        htmlFor="canary-latency"
        hint="Empty: not judged."
      >
        <input
          id="canary-latency"
          name="max_latency_ratio"
          inputMode="decimal"
          defaultValue="1.5"
          autoComplete="off"
        />
      </Field>
      <Field
        label="Cost limit (× mean)"
        htmlFor="canary-cost"
        hint="Empty: not judged."
      >
        <input
          id="canary-cost"
          name="max_cost_ratio"
          inputMode="decimal"
          defaultValue="2"
          autoComplete="off"
        />
      </Field>
      <div className="btn-row">
        <SubmitButton pendingLabel="Starting…">Start canary</SubmitButton>
      </div>
    </ActionForm>
  );
}

function Controls({ canary }: { canary: CanaryDetail }) {
  const enough = canary.comparison?.state !== "collecting";
  return (
    <>
      <ActionForm
        action={changeCanary.bind(null, canary.id)}
        className="form form-inline"
        resetOnSuccess={false}
      >
        <Field
          label="Share of requests (%)"
          htmlFor="canary-share"
          hint="A change starts the comparison again."
        >
          <input
            id="canary-share"
            name="percent"
            type="number"
            min={1}
            max={MAX_CANARY_PERCENT}
            defaultValue={canary.percent}
            required
          />
        </Field>
        <div className="btn-row">
          <SubmitButton variant="secondary">Change share</SubmitButton>
        </div>
      </ActionForm>
      <div className="row-actions">
        <ConfirmAction
          label="Promote…"
          confirmLabel={`Promote v${canary.candidate_version}`}
          variant="primary"
          prompt={
            <>
              Make version {canary.candidate_version} the active one for every
              request?
              {enough ? null : (
                <label className="check">
                  <input type="checkbox" name="accept_insufficient_evidence" />
                  There are too few requests to judge. Promote anyway.
                </label>
              )}
            </>
          }
          action={promoteCanary.bind(null, canary.id)}
        />
        <ConfirmAction
          label="Stop…"
          confirmLabel="Stop the canary"
          prompt={`End it and serve every request with version ${canary.baseline_version}?`}
          action={stopCanary.bind(null, canary.id)}
        />
      </div>
    </>
  );
}

export async function CanaryPanel({
  context,
  policy,
}: {
  context: ConsoleContext & {
    project: NonNullable<ConsoleContext["project"]>;
  };
  policy: PolicyOut;
}) {
  const canPublish = context.can(PERMISSIONS.policiesPublish);
  const base = `/api/v1/projects/${context.project.id}`;
  const list = await attempt(() =>
    call<CanaryList>(
      context.session,
      `${base}/policies/${encodeURIComponent(policy.name)}/canaries`,
      { query: { limit: LISTED } },
    ),
  );
  if (!list.ok) return <Problem error={list.error} />;
  // The newest one in full: running, or the last that ended.
  const newest = list.value.data[0];
  const detail = newest
    ? await attempt(() =>
        call<CanaryDetail>(context.session, `${base}/canaries/${newest.id}`),
      )
    : null;
  if (detail && !detail.ok) return <Problem error={detail.error} />;
  const canary = detail?.value;
  const running = canary?.status === "running";
  const canStart =
    canPublish &&
    !running &&
    policy.active_version !== null &&
    policy.versions.some((v) => !v.active);
  if (!canary && !canStart) return null;
  const now = await currentTime();
  const serving = canary && running ? canaryServing(canary) : null;

  return (
    <Panel
      id="canary"
      title="Canary"
      description="Serve a share of this policy's requests under another version, watched by guardrails that roll it back. The candidate may not loosen a hard constraint of the active version."
    >
      {canary ? (
        <>
          <p>
            <Badge presentation={canaryStatus(canary.status)} /> v
            {canary.candidate_version} against v{canary.baseline_version}, at{" "}
            {canary.percent}%, started {formatRelative(canary.created_at, now)}
            {canary.ended_at
              ? `, ended ${formatRelative(canary.ended_at, now)}`
              : ""}
            {canary.end_reason ? ` (${canaryReason(canary.end_reason)})` : ""}.
          </p>
          {serving ? (
            <Notice tone={serving.tone}>{serving.message}</Notice>
          ) : null}
          {running ? (
            <LiveRefresh
              intervalSeconds={10}
              readAt={formatTimestamp(now.toISOString())}
            />
          ) : null}
          {canary.comparison ? (
            <Arms
              canary={canary}
              comparison={canary.comparison}
              spend={context.can(PERMISSIONS.spendRead)}
            />
          ) : null}
          {running && canPublish ? <Controls canary={canary} /> : null}
        </>
      ) : null}
      {canStart ? (
        <>
          {canary ? <h3 className="subhead">Start another</h3> : null}
          <StartForm policy={policy} />
        </>
      ) : null}
      {list.value.data.length > 1 ? (
        <details className="table-toggle">
          <summary>Earlier canaries</summary>
          <ul className="plain-list">
            {list.value.data.slice(1).map((past) => (
              <li key={past.id}>
                {formatTimestamp(past.created_at)}: v{past.candidate_version}{" "}
                against v{past.baseline_version} at {past.percent}%,{" "}
                {canaryStatus(past.status).text.toLowerCase()}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </Panel>
  );
}
