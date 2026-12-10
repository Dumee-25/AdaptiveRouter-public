/**
 * Presentational building blocks for the console. Server-safe: no state, no
 * effects. Anything interactive is in `components/client`.
 *
 * The conventions: a status is always words plus a symbol (`Badge`); an
 * empty list says so and what to do next (`EmptyState`), and never shows
 * invented numbers; an error says what failed in the API's own words and
 * quotes its request id so it can be found in the logs (`Problem`).
 */
import type { ReactNode } from "react";

import type { ApiError } from "@/lib/api-client";
import type { Presentation, Tone } from "@/lib/status";

export function Badge({ presentation }: { presentation: Presentation }) {
  return (
    <span className="badge" data-tone={presentation.tone}>
      <span aria-hidden="true">{presentation.symbol}</span> {presentation.text}
    </span>
  );
}

export function Tag({ children }: { children: ReactNode }) {
  return <span className="tag">{children}</span>;
}

export function PageHeader({
  title,
  description,
  actions,
}: {
  title: string;
  description?: ReactNode;
  actions?: ReactNode;
}) {
  return (
    <header className="page-header">
      <div>
        <h1>{title}</h1>
        {description ? <p className="page-lede">{description}</p> : null}
      </div>
      {actions ? <div className="page-actions">{actions}</div> : null}
    </header>
  );
}

export function Panel({
  id,
  title,
  description,
  actions,
  children,
}: {
  id?: string;
  title?: string;
  description?: ReactNode;
  actions?: ReactNode;
  children: ReactNode;
}) {
  const headingId = id ? `${id}-heading` : undefined;
  return (
    <section
      className="panel"
      id={id}
      aria-labelledby={title ? headingId : undefined}
    >
      {title || actions ? (
        <div className="panel-head">
          <div>
            {title ? <h2 id={headingId}>{title}</h2> : null}
            {description ? <p className="panel-lede">{description}</p> : null}
          </div>
          {actions ? <div className="panel-actions">{actions}</div> : null}
        </div>
      ) : null}
      {children}
    </section>
  );
}

export function Notice({
  tone = "neutral",
  title,
  children,
}: {
  tone?: Tone;
  title?: string;
  children?: ReactNode;
}) {
  return (
    <div
      className="notice"
      data-tone={tone}
      role={tone === "bad" ? "alert" : "status"}
    >
      {title ? <strong>{title}</strong> : null}
      {children ? <div>{children}</div> : null}
    </div>
  );
}

export function EmptyState({
  title,
  children,
  action,
}: {
  title: string;
  children?: ReactNode;
  action?: ReactNode;
}) {
  return (
    <div className="empty">
      <p className="empty-title">{title}</p>
      {children ? <div className="empty-body">{children}</div> : null}
      {action ? <div className="empty-action">{action}</div> : null}
    </div>
  );
}

/** A definition list laid out as label/value pairs. */
export function Facts({
  items,
}: {
  items: Array<readonly [label: string, value: ReactNode]>;
}) {
  return (
    <dl className="facts">
      {items.map(([label, value]) => (
        <div key={label}>
          <dt>{label}</dt>
          <dd>{value}</dd>
        </div>
      ))}
    </dl>
  );
}

export function Field({
  label,
  htmlFor,
  hint,
  children,
}: {
  label: string;
  htmlFor: string;
  hint?: ReactNode;
  children: ReactNode;
}) {
  const hintId = hint ? `${htmlFor}-hint` : undefined;
  return (
    <div className="field">
      <label htmlFor={htmlFor}>{label}</label>
      {children}
      {hint ? (
        <p className="hint" id={hintId}>
          {hint}
        </p>
      ) : null}
    </div>
  );
}

export function Mono({ children }: { children: ReactNode }) {
  return <code className="mono">{children}</code>;
}

/** An API failure, shown in place of the content that could not be loaded. */
export function Problem({ error }: { error: ApiError }) {
  const unreachable = error.status === 0 || error.code === "UNAVAILABLE";
  return (
    <Notice
      tone="bad"
      title={
        unreachable ? "The control API is not reachable" : "That did not work"
      }
    >
      <p>{error.message}</p>
      {error.requestId ? (
        <p className="muted">
          Request <Mono>{error.requestId}</Mono>
        </p>
      ) : null}
    </Notice>
  );
}

export function Denied({ what }: { what: string }) {
  return (
    <Notice tone="warn" title="Your role does not include this">
      You can&apos;t {what}. Ask an owner or administrator of this organization
      if you need to.
    </Notice>
  );
}

export function TableSkeleton({ rows = 3 }: { rows?: number }) {
  return (
    <div className="skeleton" aria-hidden="true">
      {Array.from({ length: rows }, (_, index) => (
        <div key={index} className="skeleton-row" />
      ))}
    </div>
  );
}
