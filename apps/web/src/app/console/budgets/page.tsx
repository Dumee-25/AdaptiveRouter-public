import type { Metadata } from "next";
import { Suspense } from "react";

import {
  createBudget,
  deleteBudget,
  updateBudget,
} from "@/app/console/actions/budgets";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { ConfirmAction } from "@/components/client/confirm-action";
import {
  Badge,
  Denied,
  EmptyState,
  Facts,
  Field,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import type { BudgetList, BudgetOut } from "@/lib/control-api.types";
import { attempt, call, requireProjectContext } from "@/lib/dal";
import { formatTimestamp, formatUsd } from "@/lib/format";
import { PERMISSIONS } from "@/lib/permissions";
import { MODES, PERIODS } from "@/lib/spend-form";
import { budgetStatus } from "@/lib/status";

export const metadata: Metadata = { title: "Budgets" };

function ModeSelect({ id, value }: { id: string; value: string }) {
  return (
    <select id={id} name="limit_mode" defaultValue={value}>
      {MODES.map(([mode, label]) => (
        <option key={mode} value={mode}>
          {label}
        </option>
      ))}
    </select>
  );
}

function BudgetItem({
  budget,
  canManage,
}: {
  budget: BudgetOut;
  canManage: boolean;
}) {
  const current = budget.current;
  const period = budget.period === "daily" ? "Daily" : "Monthly";
  return (
    <li className="item">
      <div className="item-head">
        <div>
          <p className="item-title">
            {period} budget: {formatUsd(budget.limit_usd)}
          </p>
          <p className="muted">
            {budget.limit_mode === "hard"
              ? "Hard: a request that cannot reserve its cost is refused before any provider is called."
              : "Soft: reported, never refuses a request."}
          </p>
        </div>
        <Badge presentation={budgetStatus(budget.limit_mode, current)} />
      </div>
      <Facts
        items={[
          [
            "Period",
            `from ${current.period_start}, resets ${formatTimestamp(current.resets_at)}`,
          ],
          [
            "Spent",
            current.uncertain_usd === "0"
              ? formatUsd(current.spent_usd)
              : `${formatUsd(current.spent_usd)}, of which ${formatUsd(current.uncertain_usd)} is an upper bound (the provider reported no usage)`,
          ],
          ["Held by requests in progress", formatUsd(current.reserved_usd)],
          ["Remaining", formatUsd(current.remaining_usd)],
          [
            "Used",
            `${current.used_percent}% (alert at ${budget.alert_threshold_percent}%)`,
          ],
        ]}
      />
      {canManage ? (
        <div className="item-actions">
          <ActionForm
            action={updateBudget.bind(null, budget.id)}
            className="form-inline-compact"
            resetOnSuccess={false}
          >
            <Field label="Limit (US$)" htmlFor={`limit-${budget.id}`}>
              <input
                id={`limit-${budget.id}`}
                name="limit_usd"
                inputMode="decimal"
                required
                defaultValue={budget.limit_usd}
                autoComplete="off"
              />
            </Field>
            <Field label="Enforcement" htmlFor={`mode-${budget.id}`}>
              <ModeSelect id={`mode-${budget.id}`} value={budget.limit_mode} />
            </Field>
            <Field label="Alert at (%)" htmlFor={`alert-${budget.id}`}>
              <input
                id={`alert-${budget.id}`}
                name="alert_threshold_percent"
                inputMode="numeric"
                required
                defaultValue={budget.alert_threshold_percent}
                autoComplete="off"
              />
            </Field>
            <div className="btn-row">
              <SubmitButton variant="secondary" pendingLabel="Saving…">
                Save
              </SubmitButton>
            </div>
          </ActionForm>
          <ConfirmAction
            label="Delete…"
            confirmLabel="Delete this budget"
            prompt={
              <>
                Delete the <strong>{budget.period}</strong> budget? The
                project&apos;s spend for that period is no longer limited. What
                was spent stays recorded.
              </>
            }
            action={deleteBudget.bind(null, budget.id)}
          />
        </div>
      ) : null}
    </li>
  );
}

async function Budgets() {
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.budgetsRead)) {
    return <Denied what="see this project's budgets" />;
  }
  const canManage = context.can(PERMISSIONS.budgetsManage);
  const result = await attempt(() =>
    call<BudgetList>(
      context.session,
      `/api/v1/projects/${context.project.id}/budgets`,
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const budgets = result.value.data;
  const free = PERIODS.filter(
    ([period]) => !budgets.some((budget) => budget.period === period),
  );

  return (
    <>
      {canManage && free.length > 0 ? (
        <Panel
          title="Add a budget"
          description={
            <>
              One daily and one monthly budget per project, in US dollars,
              counted in UTC. A budget added part-way through a period counts
              what <strong>{context.project.name}</strong> has already spent in
              it.
            </>
          }
        >
          <ActionForm action={createBudget} className="form form-inline">
            <Field label="Period" htmlFor="budget-period">
              <select
                id="budget-period"
                name="period"
                defaultValue={free[0]?.[0]}
              >
                {free.map(([period, label]) => (
                  <option key={period} value={period}>
                    {label}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="Limit (US$)" htmlFor="budget-limit">
              <input
                id="budget-limit"
                name="limit_usd"
                inputMode="decimal"
                required
                autoComplete="off"
              />
            </Field>
            <Field label="Enforcement" htmlFor="budget-mode">
              <ModeSelect id="budget-mode" value="hard" />
            </Field>
            <Field
              label="Alert at (%)"
              htmlFor="budget-alert"
              hint="Shown here once this share is spent or held."
            >
              <input
                id="budget-alert"
                name="alert_threshold_percent"
                inputMode="numeric"
                defaultValue="80"
                autoComplete="off"
              />
            </Field>
            <div className="btn-row">
              <SubmitButton pendingLabel="Adding…">Add budget</SubmitButton>
            </div>
          </ActionForm>
        </Panel>
      ) : null}

      <Panel
        title={`Budgets for ${context.project.name}`}
        description="Figures are the gateway's own ledger for the current period: settled cost, and what requests still in progress hold."
      >
        {budgets.length === 0 ? (
          <EmptyState title="No budgets">
            {canManage
              ? "This project's spend is not limited. Add a daily or monthly budget above."
              : "This project's spend is not limited. An owner or administrator can add a budget."}
          </EmptyState>
        ) : (
          <ul className="items">
            {budgets.map((budget) => (
              <BudgetItem
                key={budget.id}
                budget={budget}
                canManage={canManage}
              />
            ))}
          </ul>
        )}
      </Panel>
    </>
  );
}

export default function BudgetsPage() {
  return (
    <>
      <PageHeader
        title="Budgets"
        description="Spend limits for the selected project. Before calling a provider, the gateway reserves each attempt's worst-case cost against every hard budget, atomically, so concurrent requests cannot together overspend."
      />
      <Suspense fallback={<TableSkeleton rows={3} />}>
        <Budgets />
      </Suspense>
    </>
  );
}
