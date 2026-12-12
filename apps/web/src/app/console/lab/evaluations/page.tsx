import type { Metadata } from "next";
import Link from "next/link";
import { Suspense } from "react";

import { createEvaluationSet } from "@/app/console/actions/lab";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import {
  Denied,
  EmptyState,
  Field,
  Mono,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
  Tag,
} from "@/components/ui";
import type { EvaluationSetList } from "@/lib/control-api.types";
import { attempt, call, requireProjectContext } from "@/lib/dal";
import { formatTimestamp } from "@/lib/format";
import { SCORING_METHODS } from "@/lib/lab";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Evaluation sets" };

const EXAMPLE = `{"input": "I was charged twice this month.", "expected": "billing"}
{"input": "I cannot sign in to my account.", "expected": "account"}`;

async function EvaluationSets() {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.labRead)) return <Denied what="see Lab" />;
  const canManage = context.can(PERMISSIONS.evaluationsManage);
  const result = await attempt(() =>
    call<EvaluationSetList>(
      context.session,
      `/api/v1/projects/${context.project.id}/evaluation-sets`,
      { query: { limit: 100 } },
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const sets = result.value.data;

  return (
    <>
      <Panel
        title={`Evaluation sets of ${context.project.name}`}
        description="Questions with known answers for one task class. A run scores deployments on the current version and records a quality result per deployment; a policy's quality gate admits only deployments whose result meets its bar."
      >
        {sets.length === 0 ? (
          <EmptyState title="No data: no evaluation sets">
            {canManage
              ? "Create one below."
              : "An owner or administrator can create one."}
          </EmptyState>
        ) : (
          <div className="table-wrap">
            <table className="data">
              <caption className="sr-only">Evaluation sets</caption>
              <thead>
                <tr>
                  <th scope="col">Set</th>
                  <th scope="col">Task class</th>
                  <th scope="col">Scoring</th>
                  <th scope="col" className="num">
                    Version
                  </th>
                  <th scope="col" className="num">
                    Items
                  </th>
                  <th scope="col">Pass bar</th>
                  <th scope="col">Items held</th>
                  <th scope="col">Updated</th>
                </tr>
              </thead>
              <tbody>
                {sets.map((set) => (
                  <tr key={set.id}>
                    <td>
                      <Link href={`/console/lab/evaluations/${set.id}`}>
                        {set.name}
                      </Link>{" "}
                      {set.synthetic ? <Tag>synthetic</Tag> : null}
                    </td>
                    <td>{set.task_class}</td>
                    <td>
                      <Mono>{set.scoring_method}</Mono>
                    </td>
                    <td className="num">{set.version}</td>
                    <td className="num">{set.item_count}</td>
                    <td>
                      {set.pass_bar === null
                        ? "none"
                        : `${set.pass_bar}, at least ${set.min_samples ?? 1} samples`}
                    </td>
                    <td>
                      {set.items_available
                        ? "✓ yes (sealed)"
                        : set.content_digest === null
                          ? "– not managed by Lab"
                          : "× deleted"}
                    </td>
                    <td>{formatTimestamp(set.updated_at ?? set.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Panel>

      {canManage ? (
        <Panel
          title="Create an evaluation set"
          description="The items are sealed to the Lab worker's key as they arrive: they are never shown again, never logged and never put in the request ledger. Only scoring reads them. Delete them when they are no longer needed; the results stay."
        >
          <ActionForm action={createEvaluationSet} className="form">
            <div className="form-inline">
              <Field label="Name" htmlFor="ev-name">
                <input
                  id="ev-name"
                  name="name"
                  required
                  pattern="[a-z0-9][a-z0-9._-]{0,99}"
                  autoComplete="off"
                />
              </Field>
              <Field label="Task class" htmlFor="ev-task">
                <select id="ev-task" name="task_class">
                  {context.project.task_classes.map((name) => (
                    <option key={name} value={name}>
                      {name}
                    </option>
                  ))}
                </select>
              </Field>
              <Field label="Scoring" htmlFor="ev-method">
                <select id="ev-method" name="scoring_method">
                  {SCORING_METHODS.map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </select>
              </Field>
            </div>
            <div className="form-inline">
              <Field
                label="Pass bar (0 to 1)"
                htmlFor="ev-bar"
                hint="Recorded with each result; a policy's gate sets its own bar."
              >
                <input
                  id="ev-bar"
                  name="pass_bar"
                  inputMode="decimal"
                  autoComplete="off"
                />
              </Field>
              <Field label="Minimum samples" htmlFor="ev-min">
                <input
                  id="ev-min"
                  name="min_samples"
                  inputMode="numeric"
                  autoComplete="off"
                />
              </Field>
              <Field label="Maximum answer tokens" htmlFor="ev-max">
                <input
                  id="ev-max"
                  name="max_output_tokens"
                  inputMode="numeric"
                  autoComplete="off"
                />
              </Field>
            </div>
            <Field
              label="Instructions (sent as the system message)"
              htmlFor="ev-instructions"
            >
              <input
                id="ev-instructions"
                name="instructions"
                autoComplete="off"
              />
            </Field>
            <Field
              label="Items, one JSON object per line"
              htmlFor="ev-items"
              hint={
                <>
                  Each line is <Mono>{`{"input": ..., "expected": ...}`}</Mono>.
                  Exact match expects a label; field match an object of fields;
                  schema validity{" "}
                  <Mono>{`{"required": [...], "types": {...}}`}</Mono>.
                </>
              }
            >
              <textarea
                id="ev-items"
                name="items"
                required
                rows={10}
                placeholder={EXAMPLE}
              />
            </Field>
            <label className="check">
              <input type="checkbox" name="synthetic" />
              These examples were written for testing (synthetic), not taken
              from real traffic
            </label>
            <div className="btn-row">
              <SubmitButton pendingLabel="Sealing…">Create set</SubmitButton>
            </div>
          </ActionForm>
        </Panel>
      ) : null}
    </>
  );
}

export default function EvaluationsPage() {
  return (
    <>
      <PageHeader
        title="Lab: evaluation sets"
        description={
          <>
            Measure whether a deployment answers a task class well enough to
            pass a quality gate. See also{" "}
            <Link href="/console/lab">benchmarks</Link>.
          </>
        }
      />
      <Suspense fallback={<TableSkeleton rows={4} />}>
        <EvaluationSets />
      </Suspense>
    </>
  );
}
