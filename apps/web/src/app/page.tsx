import Link from "next/link";
import { Suspense } from "react";
import { connection } from "next/server";

import { AutoRefresh } from "@/components/AutoRefresh";
import { ServiceStatusCard } from "@/components/ServiceStatusCard";
import { getServiceStatuses } from "@/lib/service-status";

const REFRESH_INTERVAL_MS = 5000;

async function LiveServiceStatus() {
  // Read at request time: health is never part of the prerendered shell.
  await connection();
  const statuses = await getServiceStatuses();

  return (
    <ul className="status-list">
      {statuses.map((status) => (
        <li key={status.id}>
          <ServiceStatusCard status={status} />
        </li>
      ))}
    </ul>
  );
}

export default function Home() {
  return (
    <main>
      <header className="masthead">
        <h1>Tenax</h1>
        <p className="tagline">Intelligent AI model routing gateway</p>
      </header>

      <p className="lede">
        Tenax sits between an application and its AI model providers and routes
        each request to an eligible model under policy. In this build, Connect
        (providers, credentials, models and API keys) and routing policies are
        managed in the console, and the gateway routes requests among each
        project&apos;s own models. Insights and Lab arrive in later phases.
      </p>

      <p className="btn-row">
        <Link href="/console" className="btn btn-primary">
          Open the console
        </Link>
        <Link href="/signup" className="btn btn-secondary">
          Create an account
        </Link>
      </p>

      <section aria-labelledby="status-heading">
        <h2 id="status-heading">Service status</h2>
        <Suspense fallback={<p className="muted">Checking services…</p>}>
          <LiveServiceStatus />
        </Suspense>
        <p className="muted">
          Read from each service&apos;s <code>/health/ready</code> endpoint when
          this page is rendered, and refreshed every{" "}
          {REFRESH_INTERVAL_MS / 1000} seconds.
        </p>
      </section>

      <AutoRefresh intervalMs={REFRESH_INTERVAL_MS} />
    </main>
  );
}
