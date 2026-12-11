import type { Metadata } from "next";
import Link from "next/link";
import { connection } from "next/server";
import { Suspense } from "react";

import {
  createKey,
  revokeKey,
  rotateKey,
  setKeyLimits,
} from "@/app/console/actions/keys";
import { ActionForm, SubmitButton } from "@/components/client/action-form";
import { ConfirmAction } from "@/components/client/confirm-action";
import {
  Badge,
  Denied,
  EmptyState,
  Facts,
  Field,
  Mono,
  PageHeader,
  Panel,
  Problem,
  TableSkeleton,
} from "@/components/ui";
import { publicGatewayUrl } from "@/lib/config";
import type { KeyList, KeyOut } from "@/lib/control-api.types";
import { attempt, call, currentTime, requireProjectContext } from "@/lib/dal";
import { formatRelative, formatTimestamp, plural } from "@/lib/format";
import { PERMISSIONS } from "@/lib/permissions";
import { keyStatus } from "@/lib/status";

export const metadata: Metadata = { title: "API keys" };

const FILTERS = [
  ["", "All"],
  ["active", "Active"],
  ["expired", "Expired"],
  ["revoked", "Revoked"],
] as const;

/** A key's limits in words; "none" when it has none. */
function describeLimits(limits: KeyOut["limits"]): string {
  const parts = [
    limits.rate_limit_rpm
      ? `${limits.rate_limit_rpm.toLocaleString("en-US")} requests per minute`
      : null,
    limits.rate_limit_tpm
      ? `${limits.rate_limit_tpm.toLocaleString("en-US")} tokens per minute`
      : null,
    limits.max_concurrent_requests
      ? `${limits.max_concurrent_requests.toLocaleString("en-US")} at once`
      : null,
  ].filter((part) => part !== null);
  return parts.length > 0 ? parts.join(" · ") : "none";
}

function LimitsForm({ apiKey }: { apiKey: KeyOut }) {
  const fields = [
    ["rate_limit_rpm", "Requests per minute"],
    ["rate_limit_tpm", "Tokens per minute"],
    ["max_concurrent_requests", "Requests at once"],
  ] as const;
  return (
    <ActionForm
      action={setKeyLimits.bind(null, apiKey.id)}
      className="form-inline-compact"
      resetOnSuccess={false}
    >
      {fields.map(([name, label]) => (
        <Field key={name} label={label} htmlFor={`${name}-${apiKey.id}`}>
          <input
            id={`${name}-${apiKey.id}`}
            name={name}
            inputMode="numeric"
            defaultValue={apiKey.limits[name] ?? ""}
            placeholder="no limit"
            autoComplete="off"
          />
        </Field>
      ))}
      <div className="btn-row">
        <SubmitButton variant="secondary" pendingLabel="Saving…">
          Save limits
        </SubmitButton>
      </div>
    </ActionForm>
  );
}

function KeyItem({
  apiKey,
  canRevoke,
  canLimit,
  now,
}: {
  apiKey: KeyOut;
  canRevoke: boolean;
  canLimit: boolean;
  now: Date;
}) {
  const status = keyStatus(apiKey.status);
  return (
    <li className="item">
      <div className="item-head">
        <div>
          <p className="item-title">{apiKey.name}</p>
          <p className="muted">
            <Mono>{apiKey.key_prefix}…</Mono>
          </p>
        </div>
        <Badge presentation={status} />
      </div>
      <Facts
        items={[
          ["Created", formatTimestamp(apiKey.created_at)],
          [
            "Expires",
            apiKey.expires_at
              ? `${formatTimestamp(apiKey.expires_at)} (${formatRelative(apiKey.expires_at, now)})`
              : "never",
          ],
          [
            "Last used",
            apiKey.last_used_at
              ? `${formatRelative(apiKey.last_used_at, now)}`
              : "not yet",
          ],
          [
            "Can",
            apiKey.scopes.join(", ") === "inference"
              ? "call the gateway"
              : apiKey.scopes.join(", "),
          ],
          ["Limits", describeLimits(apiKey.limits)],
        ]}
      />
      {canLimit && apiKey.status !== "revoked" ? (
        <div className="item-actions">
          <LimitsForm apiKey={apiKey} />
        </div>
      ) : null}
      {canRevoke && apiKey.status === "active" ? (
        <div className="item-actions">
          <ActionForm
            action={rotateKey.bind(null, apiKey.id)}
            className="form-inline-compact"
          >
            <Field
              label="Replace this key; the old one keeps working for"
              htmlFor={`grace-${apiKey.id}`}
            >
              <select
                id={`grace-${apiKey.id}`}
                name="grace"
                defaultValue="hour"
              >
                <option value="now">Not at all: revoke it now</option>
                <option value="hour">1 hour</option>
                <option value="day">24 hours</option>
                <option value="week">7 days</option>
              </select>
            </Field>
            <div className="btn-row">
              <SubmitButton variant="secondary" pendingLabel="Rotating…">
                Rotate key
              </SubmitButton>
            </div>
          </ActionForm>
          <ConfirmAction
            label="Revoke…"
            confirmLabel="Revoke this key"
            prompt={
              <>
                Revoke <strong>{apiKey.name}</strong>? Applications using it
                will be refused from the next request. This cannot be undone.
              </>
            }
            action={revokeKey.bind(null, apiKey.id)}
          />
        </div>
      ) : null}
    </li>
  );
}

async function Keys({
  searchParams,
}: {
  searchParams: PageProps<"/console/keys">["searchParams"];
}) {
  const query = await searchParams;
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.keysRead))
    return <Denied what="see this project's API keys" />;
  const canCreate = context.can(PERMISSIONS.keysCreate);
  const canRevoke = context.can(PERMISSIONS.keysRevoke);
  const canLimit = context.can(PERMISSIONS.limitsManage);

  const wanted = typeof query.status === "string" ? query.status : "";
  const filter = FILTERS.some(([value]) => value === wanted) ? wanted : "";
  const result = await attempt(() =>
    call<KeyList>(
      context.session,
      `/api/v1/projects/${context.project.id}/keys`,
      {
        query: { limit: 100, status: filter === "" ? undefined : filter },
      },
    ),
  );
  if (!result.ok) return <Problem error={result.error} />;
  const keys = result.value.data;
  const now = await currentTime();

  return (
    <>
      {canCreate ? (
        <Panel
          title="Create a key"
          description={
            <>
              A key lets one application call the gateway for{" "}
              <strong>{context.project.name}</strong> and nothing else: it
              cannot sign in here or change anything. It is shown once, when you
              create it.
            </>
          }
        >
          <ActionForm action={createKey} className="form form-inline">
            <Field
              label="Name"
              htmlFor="key-name"
              hint="What it is used for, so you can tell keys apart later."
            >
              <input
                id="key-name"
                name="name"
                required
                maxLength={100}
                autoComplete="off"
              />
            </Field>
            <Field
              label="Lifetime"
              htmlFor="key-lifetime"
              hint="A key that expires is a smaller risk if it leaks."
            >
              <select id="key-lifetime" name="lifetime" defaultValue="90">
                <option value="30">30 days</option>
                <option value="90">90 days</option>
                <option value="365">1 year</option>
                <option value="never">Never expires</option>
              </select>
            </Field>
            <div className="btn-row">
              <SubmitButton pendingLabel="Creating…">Create key</SubmitButton>
            </div>
          </ActionForm>
        </Panel>
      ) : null}

      <Panel
        title={`Keys for ${context.project.name}`}
        description={`${plural(result.value.total, "key")}${filter ? ` (${filter})` : ""}. Secrets are never shown again; the prefix is only there to recognise a key.`}
        actions={
          <nav aria-label="Filter keys" className="filters">
            {FILTERS.map(([value, label]) => (
              <Link
                key={label}
                href={
                  value === ""
                    ? "/console/keys"
                    : `/console/keys?status=${value}`
                }
                className="filter"
                aria-current={value === filter ? "true" : undefined}
              >
                {label}
              </Link>
            ))}
          </nav>
        }
      >
        {keys.length === 0 ? (
          <EmptyState title={filter ? `No ${filter} keys` : "No keys yet"}>
            {canCreate
              ? "Create one above, then give it to the application that will call the gateway."
              : "Someone with permission to create keys can add one."}
          </EmptyState>
        ) : (
          <ul className="items">
            {keys.map((apiKey) => (
              <KeyItem
                key={apiKey.id}
                apiKey={apiKey}
                canRevoke={canRevoke}
                canLimit={canLimit}
                now={now}
              />
            ))}
          </ul>
        )}
      </Panel>
    </>
  );
}

async function Example() {
  await connection(); // the gateway address is read when the page is requested
  return (
    <pre className="code" aria-label="Example request">
      {`curl ${publicGatewayUrl()}/v1/chat/completions \\
  -H "Authorization: Bearer <your API key>" \\
  -H "Content-Type: application/json" \\
  -d '{"model": "tenax/auto", "messages": [{"role": "user", "content": "Say hello."}]}'`}
    </pre>
  );
}

export default function KeysPage({ searchParams }: PageProps<"/console/keys">) {
  return (
    <>
      <PageHeader
        title="API keys"
        description="Virtual keys applications use to call the gateway. Each belongs to one project, so what it can reach is exactly that project's models and policies."
      />
      <Suspense fallback={<TableSkeleton rows={4} />}>
        <Keys searchParams={searchParams} />
      </Suspense>
      <Panel
        title="Using a key"
        description="An example: send it as a bearer token. The gateway speaks the OpenAI Chat Completions format."
      >
        <Suspense fallback={<TableSkeleton rows={2} />}>
          <Example />
        </Suspense>
      </Panel>
    </>
  );
}
