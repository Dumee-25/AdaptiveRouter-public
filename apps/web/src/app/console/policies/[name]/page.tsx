import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";
import { Suspense } from "react";

import {
  activateVersion,
  rollbackPolicy,
  setDefaultPolicy,
  setShadowVersion,
} from "@/app/console/actions/policies";
import { CanaryPanel } from "@/components/canary";
import { ConfirmAction } from "@/components/client/confirm-action";
import {
  Denied,
  Field,
  Notice,
  PageHeader,
  Panel,
  Problem,
  Tag,
  TableSkeleton,
} from "@/components/ui";
import { ApiError } from "@/lib/api-client";
import type {
  MemberList,
  PolicyList,
  PolicyOut,
  VersionDetail,
} from "@/lib/control-api.types";
import {
  attempt,
  call,
  currentTime,
  fetchAll,
  requireProjectContext,
} from "@/lib/dal";
import { countChanges, diffLines, documentLines } from "@/lib/diff";
import { formatRelative, formatTimestamp, shortId } from "@/lib/format";
import { PERMISSIONS } from "@/lib/permissions";

export const metadata: Metadata = { title: "Policy" };

function who(publishedBy: string, emails: Map<string, string>): string {
  if (publishedBy.startsWith("user:")) {
    const id = publishedBy.slice("user:".length);
    return emails.get(id) ?? `a member (${shortId(id)})`;
  }
  return publishedBy === "seed" ? "the development seed" : publishedBy;
}

function intOf(value: string | string[] | undefined): number | null {
  if (typeof value !== "string" || !/^\d{1,6}$/.test(value)) return null;
  return Number.parseInt(value, 10);
}

async function Detail({
  params,
  searchParams,
}: {
  params: PageProps<"/console/policies/[name]">["params"];
  searchParams: PageProps<"/console/policies/[name]">["searchParams"];
}) {
  const { name } = await params;
  const query = await searchParams;
  const context = await requireProjectContext();
  if (!context.can(PERMISSIONS.policiesRead))
    return <Denied what="see this policy" />;
  const canPublish = context.can(PERMISSIONS.policiesPublish);
  const canValidate = context.can(PERMISSIONS.policiesValidate);
  const base = `/api/v1/projects/${context.project.id}`;
  const policyPath = `${base}/policies/${encodeURIComponent(name)}`;

  const [policy, routing] = await Promise.all([
    attempt(() => call<PolicyOut>(context.session, policyPath)),
    attempt(() => call<PolicyList>(context.session, `${base}/policies`)),
  ]);
  if (!policy.ok) {
    if (policy.error instanceof ApiError && policy.error.status === 404)
      notFound();
    return <Problem error={policy.error} />;
  }
  const detail = policy.value;
  const shadow = routing.ok ? routing.value.shadow : null;

  // People, for "published by": only if the role may see the member list.
  const emails = new Map<string, string>();
  if (context.can(PERMISSIONS.membersRead)) {
    const members = await attempt(() =>
      fetchAll<MemberList["data"][number]>(
        context.session,
        `/api/v1/organizations/${context.membership.organization_id}/members`,
      ),
    );
    if (members.ok)
      for (const m of members.value) emails.set(m.user_id, m.email);
  }

  const viewing = intOf(query.view);
  const baseVersion = intOf(query.base);
  const compareVersion = intOf(query.compare);
  const [viewDoc, baseDoc, compareDoc] = await Promise.all(
    [viewing, baseVersion, compareVersion].map((version) =>
      version === null
        ? Promise.resolve(null)
        : attempt(() =>
            call<VersionDetail>(
              context.session,
              `${policyPath}/versions/${version}`,
            ),
          ),
    ),
  );

  const published = intOf(query.published);
  const now = await currentTime();
  const hasActive = detail.active_version !== null;
  const hasEarlier =
    hasActive &&
    detail.versions.some((v) => v.version < (detail.active_version ?? 0));

  const diff =
    baseDoc?.ok && compareDoc?.ok
      ? diffLines(
          documentLines(baseDoc.value.document),
          documentLines(compareDoc.value.document),
        )
      : null;

  return (
    <>
      <PageHeader
        title={detail.name}
        description={
          <>
            <Link href="/console/policies">Policies</Link> ·{" "}
            {context.project.name}
          </>
        }
        actions={
          canValidate || canPublish ? (
            <Link
              href={`/console/policies/new?from=${encodeURIComponent(detail.name)}&version=${detail.latest_version}`}
              className="btn btn-secondary"
            >
              Edit as a new version
            </Link>
          ) : null
        }
      />

      {published !== null ? (
        <Notice tone="ok" title={`Version ${published} published`}>
          {query.new === "0"
            ? "That document was identical to the latest version, so nothing new was added."
            : "It is not serving yet: a published version does nothing until you activate it."}
        </Notice>
      ) : null}

      <Panel title="In force">
        <p>
          {hasActive
            ? `Version ${detail.active_version} is the one new requests use.`
            : "No version is active, so this policy serves nothing yet."}{" "}
          {detail.default ? <Tag>default policy</Tag> : null}
          {shadow?.policy === detail.name ? (
            <Tag>observing v{shadow.version}</Tag>
          ) : null}
        </p>
        {canPublish ? (
          <div className="row-actions">
            {hasActive && !detail.default ? (
              <ConfirmAction
                label="Make this the default"
                confirmLabel="Make default"
                variant="primary"
                prompt={`Use “${detail.name}” for every request in this project that names no policy?`}
                action={setDefaultPolicy.bind(null, detail.name)}
              />
            ) : null}
            {hasEarlier ? (
              <ConfirmAction
                label="Roll back…"
                confirmLabel="Roll back"
                prompt="Re-activate the version before the active one? It applies from the next request."
                action={rollbackPolicy.bind(null, detail.name)}
              />
            ) : null}
          </div>
        ) : null}
      </Panel>

      <CanaryPanel context={context} policy={detail} />

      <Panel
        title="Versions"
        description="Published versions are immutable. Activating one changes what serves from the next request, and activating an earlier one is a rollback."
      >
        <div className="table-wrap">
          <table className="data">
            <caption className="sr-only">Versions of {detail.name}</caption>
            <thead>
              <tr>
                <th scope="col">Version</th>
                <th scope="col">Published</th>
                <th scope="col">By</th>
                <th scope="col">State</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {detail.versions.map((version) => (
                <tr key={version.version}>
                  <th scope="row">
                    v{version.version}
                    <span className="row-sub mono">
                      {version.document_hash.slice(0, 12)}
                    </span>
                  </th>
                  <td title={formatTimestamp(version.published_at)}>
                    {formatRelative(version.published_at, now)}
                  </td>
                  <td>{who(version.published_by, emails)}</td>
                  <td>
                    {version.active ? <Tag>in force</Tag> : null}
                    {version.shadow ? <Tag>observed</Tag> : null}
                  </td>
                  <td>
                    <div className="row-actions">
                      <Link
                        href={`/console/policies/${encodeURIComponent(detail.name)}?view=${version.version}`}
                        className="btn btn-quiet btn-small"
                      >
                        View
                      </Link>
                      {canPublish && !version.active ? (
                        <ConfirmAction
                          label="Activate…"
                          confirmLabel={`Activate v${version.version}`}
                          variant="primary"
                          prompt={`Make version ${version.version} the one new requests use?`}
                          action={activateVersion.bind(
                            null,
                            detail.name,
                            version.version,
                          )}
                        />
                      ) : null}
                      {canPublish && !version.shadow ? (
                        <ConfirmAction
                          label="Observe…"
                          confirmLabel="Observe"
                          variant="secondary"
                          prompt={`Evaluate version ${version.version} beside what is served and record what it would have chosen? It changes no response.`}
                          action={setShadowVersion.bind(
                            null,
                            detail.name,
                            version.version,
                          )}
                        />
                      ) : null}
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </Panel>

      {viewDoc ? (
        <Panel
          title={`Version ${viewing}`}
          description="The document exactly as published."
        >
          {viewDoc.ok ? (
            <pre className="code" aria-label={`Version ${viewing} document`}>
              {documentLines(viewDoc.value.document).join("\n")}
            </pre>
          ) : (
            <Problem error={viewDoc.error} />
          )}
        </Panel>
      ) : null}

      {detail.versions.length > 1 ? (
        <Panel
          title="Compare two versions"
          description="What changed between them, line by line."
        >
          <form method="get" className="form form-inline">
            <Field label="From" htmlFor="base">
              <select
                id="base"
                name="base"
                defaultValue={baseVersion ?? detail.versions[1]?.version}
              >
                {detail.versions.map((v) => (
                  <option key={v.version} value={v.version}>
                    v{v.version}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="To" htmlFor="compare">
              <select
                id="compare"
                name="compare"
                defaultValue={compareVersion ?? detail.versions[0]?.version}
              >
                {detail.versions.map((v) => (
                  <option key={v.version} value={v.version}>
                    v{v.version}
                  </option>
                ))}
              </select>
            </Field>
            <div className="btn-row">
              <button type="submit" className="btn btn-secondary">
                Compare
              </button>
            </div>
          </form>
          {baseDoc?.ok && compareDoc?.ok ? (
            diff === null ? (
              <p className="muted">
                These documents are too large to compare here.
              </p>
            ) : (
              <>
                <p className="muted">
                  v{baseVersion} → v{compareVersion}: {countChanges(diff).added}{" "}
                  added, {countChanges(diff).removed} removed.
                </p>
                <pre className="code diff" aria-label="Differences">
                  {diff.map((line, index) => (
                    <span
                      key={index}
                      className="diff-line"
                      data-kind={line.kind}
                    >
                      <span aria-hidden="true">
                        {line.kind === "add"
                          ? "+ "
                          : line.kind === "del"
                            ? "− "
                            : "  "}
                      </span>
                      <span className="sr-only">
                        {line.kind === "add"
                          ? "added: "
                          : line.kind === "del"
                            ? "removed: "
                            : ""}
                      </span>
                      {line.text}
                    </span>
                  ))}
                </pre>
              </>
            )
          ) : baseDoc && !baseDoc.ok ? (
            <Problem error={baseDoc.error} />
          ) : compareDoc && !compareDoc.ok ? (
            <Problem error={compareDoc.error} />
          ) : null}
        </Panel>
      ) : null}
    </>
  );
}

export default function PolicyPage(
  props: PageProps<"/console/policies/[name]">,
) {
  return (
    <Suspense fallback={<TableSkeleton rows={5} />}>
      <Detail params={props.params} searchParams={props.searchParams} />
    </Suspense>
  );
}
