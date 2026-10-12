import type { ServiceState, ServiceStatus } from "@/lib/service-status";

// State is always conveyed by text and a symbol, never by colour alone.
const STATE_PRESENTATION: Record<
  ServiceState,
  { symbol: string; text: string }
> = {
  ok: { symbol: "✓", text: "Healthy" },
  unavailable: { symbol: "!", text: "Not ready" },
  unreachable: { symbol: "×", text: "Unreachable" },
};

function formatTime(iso: string): string {
  return `${iso.slice(11, 19)} UTC`;
}

export function ServiceStatusCard({ status }: { status: ServiceStatus }) {
  const presentation = STATE_PRESENTATION[status.state];
  const checks = Object.entries(status.checks);

  return (
    <article className="card" data-state={status.state}>
      <div className="card-head">
        <h3>{status.label}</h3>
        <span className="badge" data-state={status.state}>
          <span aria-hidden="true">{presentation.symbol}</span>{" "}
          {presentation.text}
        </span>
      </div>

      {checks.length > 0 ? (
        <dl className="checks">
          {checks.map(([name, state]) => (
            <div key={name}>
              <dt>{name}</dt>
              <dd>{state}</dd>
            </div>
          ))}
        </dl>
      ) : null}

      <p className="meta">
        {status.httpStatus !== null
          ? `HTTP ${status.httpStatus}`
          : "No response"}
        {status.latencyMs !== null ? ` · ${status.latencyMs} ms` : ""}
        {` · checked ${formatTime(status.checkedAt)}`}
      </p>
    </article>
  );
}
