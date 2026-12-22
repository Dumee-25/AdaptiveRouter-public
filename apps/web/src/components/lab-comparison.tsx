/**
 * A live run's paired comparison: does a policy differ from the reference, and
 * where did it go wrong (ADR 0048). Every number is from the stored report.
 */
import { Badge, Mono, Notice, Panel } from "@/components/ui";
import {
  consistency,
  durationInterval,
  findingLabel,
  points,
  pointsInterval,
  rate,
  rateInterval,
  signedDuration,
  signedUsd,
} from "@/lib/adaptive";
import {
  howWrong,
  type ComparedPolicy,
  type LabReport,
  type PairedRate,
  type PolicyFailures,
  type PriorCheck,
} from "@/lib/lab";

function Paired({ label, pair }: { label: string; pair: PairedRate }) {
  return (
    <tr>
      <th scope="row">{label}</th>
      <td className="num">{pair.cases}</td>
      <td className="num">
        {rate(pair.reference.rate)}
        <span className="row-sub">{rateInterval(pair.reference.interval)}</span>
      </td>
      <td className="num">
        {rate(pair.policy.rate)}
        <span className="row-sub">{rateInterval(pair.policy.interval)}</span>
      </td>
      <td className="num">
        {points(pair.difference)}
        <span className="row-sub">{pointsInterval(pair.interval)}</span>
      </td>
      <td>
        <Badge presentation={findingLabel(pair.finding)} />
        <span className="row-sub">
          they differ on {pair.only_reference + pair.only_policy} cases; exact p{" "}
          {pair.p_value < 0.001 ? "< 0.001" : `= ${pair.p_value.toFixed(3)}`}
        </span>
      </td>
    </tr>
  );
}

function Failures({ failures }: { failures: PolicyFailures }) {
  const { how } = failures;
  return (
    <>
      <p>
        Wrong on {failures.policy_wrong} cases: {how.wrong_answer} wrong
        answers, {how.call_failed} failed calls, {how.refused} refusals. It
        fixed {failures.improvement_count} cases the reference got wrong and
        broke {failures.regression_count} it got right.
      </p>
      {failures.regressions.length > 0 ? (
        <details className="table-toggle">
          <summary>
            Cases it broke ({failures.regressions.length}
            {failures.regressions.length < failures.regression_count
              ? ` of ${failures.regression_count}`
              : ""}
            )
          </summary>
          <ul className="plain-list">
            {failures.regressions.map((failure) => (
              <li key={failure.case_id}>
                <Mono>{failure.case_id}</Mono> ({failure.task_class}):{" "}
                {howWrong(failure.how)}
                {failure.served_alias ? (
                  <>
                    {" "}
                    from <Mono>{failure.served_alias}</Mono>
                  </>
                ) : null}
                {failure.error_code ? (
                  <>
                    {" "}
                    (<Mono>{failure.error_code}</Mono>)
                  </>
                ) : null}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
      {failures.by_task_class.length > 1 ? (
        <ul className="plain-list">
          {failures.by_task_class.map((part) => (
            <li key={part.task_class}>
              <Mono>{part.task_class}</Mono>: {part.policy_correct} of{" "}
              {part.cases} right, the reference {part.reference_correct}
            </li>
          ))}
        </ul>
      ) : null}
    </>
  );
}

function Compared({
  policy,
  label,
  reference,
}: {
  policy: ComparedPolicy;
  label: string;
  reference: string;
}) {
  return (
    <>
      <h3 className="subhead">
        {label} against {reference}
      </h3>
      {policy.improvement_shown ? (
        <Notice tone="ok" title="Improvement shown">
          More correct answers on these cases than chance explains, with every
          hard constraint at least as strict.
        </Notice>
      ) : null}
      {policy.constraints.kept ? null : (
        <Notice tone="bad" title="Looser constraints than the reference">
          {policy.constraints.loosened
            .map((item) => `${item.path}: ${item.message}`)
            .join("; ")}
          . Whatever it gained is not an improvement under the same rules.
        </Notice>
      )}
      <div className="table-wrap">
        <table className="data">
          <caption className="sr-only">
            {label} against {reference}, on the same cases
          </caption>
          <thead>
            <tr>
              <th scope="col">On the same cases</th>
              <th scope="col" className="num">
                Cases
              </th>
              <th scope="col" className="num">
                {reference}
              </th>
              <th scope="col" className="num">
                {label}
              </th>
              <th scope="col" className="num">
                Difference
              </th>
              <th scope="col">Shown?</th>
            </tr>
          </thead>
          <tbody>
            {policy.quality ? (
              <Paired label="Correct answers" pair={policy.quality} />
            ) : null}
            {policy.success ? (
              <Paired label="Answered at all" pair={policy.success} />
            ) : null}
          </tbody>
        </table>
      </div>
      <p>
        Latency, median difference:{" "}
        {signedDuration(policy.latency.median_difference_ms)} (
        {durationInterval(policy.latency.interval)}). Cost, median difference
        per call: {signedUsd(policy.cost.median_difference_usd)}
        {policy.cost.interval_usd
          ? ` (95% interval ${signedUsd(policy.cost.interval_usd.lower)} to ${signedUsd(policy.cost.interval_usd.upper)})`
          : ""}
        {policy.cost.uncertain_pairs > 0
          ? `, ${policy.cost.uncertain_pairs} calls uncertain`
          : ""}
        .
      </p>
      {policy.failures ? <Failures failures={policy.failures} /> : null}
    </>
  );
}

function Priors({ checks }: { checks: PriorCheck[] }) {
  return (
    <div className="table-wrap">
      <table className="data">
        <caption>
          Quality priors against these cases: does the pass rate the gates act
          on hold for cases it was not measured on?
        </caption>
        <thead>
          <tr>
            <th scope="col">Deployment</th>
            <th scope="col">Evaluation set</th>
            <th scope="col" className="num">
              Prior
            </th>
            <th scope="col" className="num">
              Measured here
            </th>
            <th scope="col">Holds?</th>
          </tr>
        </thead>
        <tbody>
          {checks.map((entry) => (
            <tr key={`${entry.deployment_id}-${entry.evaluation_set}`}>
              <th scope="row">
                <Mono>{entry.alias}</Mono>
              </th>
              <td>
                {entry.evaluation_set} v{entry.evaluation_set_version}
              </td>
              <td className="num">
                {rate(entry.prior.rate)}
                <span className="row-sub">
                  {entry.prior.samples} items;{" "}
                  {rateInterval(entry.prior.interval)}
                </span>
              </td>
              <td className="num">
                {rate(entry.measured.rate)}
                <span className="row-sub">
                  {entry.measured.samples} cases;{" "}
                  {rateInterval(entry.measured.interval)}
                </span>
              </td>
              <td>
                <Badge presentation={consistency(entry.consistent)} />
                <span className="row-sub">
                  {points(entry.difference)}; {pointsInterval(entry.interval)}
                </span>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const HELD_OUT: Record<string, string> = {
  held_out:
    "The cases were checked against the items of the evaluation sets behind the policies' quality gates.",
  unverified:
    "It could not be checked whether these cases repeat evaluation items, so no improvement is claimed.",
  no_evidence_used: "No policy here uses quality evidence.",
};

export function LabComparison({ report }: { report: LabReport }) {
  const comparison = report.comparison;
  if (!comparison) return null;
  if (comparison.policies.length === 0 && comparison.calibration.length === 0)
    return null;
  const labels = new Map(report.policies.map((p) => [p.key, p.label]));
  const reference = labels.get(comparison.reference) ?? comparison.reference;
  const left = comparison.held_out.overlapping_cases_left_out;
  return (
    <Panel
      title="Is it better?"
      description={`Each policy against ${reference}, case by case. ${HELD_OUT[comparison.held_out.status] ?? ""}${left > 0 ? ` ${left} repeated an evaluation item and were left out.` : ""}`}
    >
      {comparison.policies.map((policy) => (
        <Compared
          key={policy.key}
          policy={policy}
          label={labels.get(policy.key) ?? policy.key}
          reference={reference}
        />
      ))}
      {comparison.calibration.length > 0 ? (
        <Priors checks={comparison.calibration} />
      ) : null}
      <ul className="muted">
        {comparison.notes.map((note) => (
          <li key={note}>{note}</li>
        ))}
      </ul>
    </Panel>
  );
}
