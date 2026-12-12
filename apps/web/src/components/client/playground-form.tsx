"use client";

/**
 * The Lab playground: one prompt, routed under a policy and sent through the
 * gateway to a deployment on the operator's Lab list.
 *
 * The answer lives only in this component's state, from the action's result:
 * not in the URL, storage, a cookie or a cache, and the server keeps no copy. It
 * is gone when the person clears it or leaves the page.
 */
import Link from "next/link";
import { useActionState, useState, useTransition, type FormEvent } from "react";

import {
  callPlayground,
  type PlaygroundState,
} from "@/app/console/actions/lab";
import { Badge, Facts, Field, Mono, Notice } from "@/components/ui";
import type { PlaygroundResult } from "@/lib/control-api.types";
import { formatDuration, formatUsd } from "@/lib/format";
import { outcomeLabel } from "@/lib/lab";

const IDLE: PlaygroundState = { status: "idle" };

interface Candidate {
  deployment: string;
  eligible: boolean;
  reasons?: string[];
}

function candidatesOf(decision: Record<string, unknown>): Candidate[] {
  const list = decision.candidates;
  if (!Array.isArray(list)) return [];
  return list.filter(
    (item): item is Candidate =>
      typeof item === "object" &&
      item !== null &&
      typeof (item as Candidate).deployment === "string",
  );
}

function Result({
  result,
  canTrace,
  onClear,
}: {
  result: PlaygroundResult;
  canTrace: boolean;
  onClear: () => void;
}) {
  const outcome = result.outcome;
  const decision = result.decision;
  const selected =
    typeof decision.selected_deployment === "string"
      ? decision.selected_deployment
      : null;
  const reason =
    typeof decision.selection_reason === "string"
      ? decision.selection_reason
      : null;
  const candidates = candidatesOf(decision);
  return (
    <section className="panel" aria-labelledby="playground-result">
      <div className="panel-head">
        <div>
          <h2 id="playground-result">Result (live measured)</h2>
          <p className="panel-lede">
            Shown once. Tenax kept no copy of the prompt or the answer; the call
            is in the ledger without its content.
          </p>
        </div>
        <div className="panel-actions">
          <button type="button" className="btn btn-quiet" onClick={onClear}>
            Clear
          </button>
        </div>
      </div>
      <Facts
        items={[
          [
            "Outcome",
            <Badge key="o" presentation={outcomeLabel(outcome.status)} />,
          ],
          ...(outcome.code
            ? ([["Code", <Mono key="c">{outcome.code}</Mono>]] as const)
            : []),
          [
            "Policy",
            `${String(result.policy.name ?? "?")} v${String(result.policy.version ?? "?")}${result.policy.alias ? `, sent to ${String(result.policy.alias)} only` : ""}`,
          ],
          [
            "Router chose",
            selected
              ? `${selected} (${reason ?? "?"})`
              : "no eligible deployment",
          ],
          ["Served by", outcome.served_alias ?? "—"],
          ["Attempts", String(outcome.attempts)],
          ["Duration", formatDuration(outcome.duration_ms)],
          ["First byte", formatDuration(outcome.ttfb_ms)],
          [
            "Tokens (in / out)",
            outcome.input_tokens === null || outcome.output_tokens === null
              ? "not reported"
              : `${outcome.input_tokens} / ${outcome.output_tokens}`,
          ],
          [
            "Cost",
            outcome.cost_usd === null
              ? "—"
              : `${outcome.cost_uncertain ? "≤ " : ""}${formatUsd(outcome.cost_usd)}${outcome.cost_uncertain ? " (upper bound: usage not reported)" : ""}`,
          ],
          [
            "Trace",
            outcome.request_id && canTrace ? (
              <Link
                key="t"
                href={`/console/insights/requests/${outcome.request_id}`}
              >
                <Mono>{outcome.request_id}</Mono>
              </Link>
            ) : (
              (outcome.request_id ?? "—")
            ),
          ],
        ]}
      />
      {result.content !== null && result.content !== undefined ? (
        <pre className="lab-answer" tabIndex={0}>
          {result.content}
        </pre>
      ) : null}
      <div className="table-wrap">
        <table className="data">
          <caption>
            Candidates: only deployments on the Lab list (
            {result.considered.join(", ") || "none"}) are considered
          </caption>
          <thead>
            <tr>
              <th scope="col">Deployment</th>
              <th scope="col">Eligible</th>
              <th scope="col">Why not</th>
            </tr>
          </thead>
          <tbody>
            {candidates.map((candidate) => (
              <tr key={candidate.deployment}>
                <td>{candidate.deployment}</td>
                <td>
                  <span aria-hidden="true">
                    {candidate.eligible ? "✓" : "×"}
                  </span>{" "}
                  {candidate.eligible ? "yes" : "no"}
                </td>
                <td>
                  {(candidate.reasons ?? []).map((code) => (
                    <Mono key={code}>{code} </Mono>
                  ))}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

export function PlaygroundForm({
  taskClasses,
  policies,
  aliases,
  canTrace,
}: {
  taskClasses: readonly string[];
  policies: readonly string[];
  aliases: readonly string[];
  canTrace: boolean;
}) {
  const [state, run, pending] = useActionState(callPlayground, IDLE);
  const [, startTransition] = useTransition();
  const [cleared, setCleared] = useState<PlaygroundState | null>(null);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    startTransition(() => run(data));
  }

  return (
    <>
      <form onSubmit={submit} className="form">
        <div className="form-inline">
          <Field label="Task class" htmlFor="pg-task">
            <select id="pg-task" name="task_class" defaultValue="general">
              {taskClasses.map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Policy" htmlFor="pg-policy">
            <select id="pg-policy" name="policy" defaultValue="">
              <option value="">The project&apos;s default</option>
              {policies.map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
            </select>
          </Field>
          <Field
            label="Send to"
            htmlFor="pg-alias"
            hint="One alias, under the policy's constraints; or let the router choose."
          >
            <select id="pg-alias" name="alias" defaultValue="">
              <option value="">The router&apos;s choice</option>
              {aliases.map((name) => (
                <option key={name} value={name}>
                  {name}
                </option>
              ))}
            </select>
          </Field>
          <Field label="Maximum tokens" htmlFor="pg-max">
            <input
              id="pg-max"
              name="max_tokens"
              inputMode="numeric"
              defaultValue="128"
              autoComplete="off"
            />
          </Field>
        </div>
        <Field label="System message (optional)" htmlFor="pg-system">
          <input id="pg-system" name="system" autoComplete="off" />
        </Field>
        <Field label="Message" htmlFor="pg-message">
          <textarea id="pg-message" name="message" required rows={5} />
        </Field>
        <label className="check">
          <input type="checkbox" name="stream" />
          Stream (measures time to first byte)
        </label>
        <div className="btn-row">
          <button
            type="submit"
            className="btn btn-primary"
            disabled={pending}
            aria-busy={pending}
          >
            {pending ? "Calling…" : "Send"}
          </button>
        </div>
        <div className="action-message" aria-live="polite">
          {state.status === "error" ? (
            <Notice tone="bad">
              {state.message}
              {state.details && state.details.length > 0 ? (
                <ul className="findings">
                  {state.details.map((item) => (
                    <li key={item}>{item}</li>
                  ))}
                </ul>
              ) : null}
            </Notice>
          ) : null}
        </div>
      </form>
      {state.status === "done" && cleared !== state ? (
        <Result
          result={state.result}
          canTrace={canTrace}
          onClear={() => setCleared(state)}
        />
      ) : null}
    </>
  );
}
