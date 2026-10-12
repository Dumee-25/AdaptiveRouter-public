/**
 * Live health of the backend services, read server-side at request time.
 *
 * The browser never calls the gateway or control API directly: this module runs
 * on the web server, which reaches them over the internal network using URLs
 * from runtime environment variables (not baked into the build).
 */

export type ServiceId = "gateway" | "control-api";

/**
 * ok          - the service answered /health/ready with 200 and status "ok".
 * unavailable - the service answered, but reports it is not ready.
 * unreachable - no usable answer: connection error, timeout or a malformed body.
 */
export type ServiceState = "ok" | "unavailable" | "unreachable";

export interface ServiceStatus {
  id: ServiceId;
  label: string;
  state: ServiceState;
  httpStatus: number | null;
  latencyMs: number | null;
  /** Named checks reported by the service, e.g. { database: "ok" }. */
  checks: Record<string, string>;
  /** ISO 8601, UTC. */
  checkedAt: string;
}

export interface ServiceTarget {
  id: ServiceId;
  label: string;
  /** Full URL of the readiness endpoint. */
  url: string;
}

type Fetch = (input: string, init?: RequestInit) => Promise<Response>;

// Must exceed the time a backend may spend probing its own dependencies (the
// gateway's upstream probe is capped at 2 s, the control API's database probe at
// 2.5 s). Otherwise a backend that is slowly answering "not ready" would be
// misreported as unreachable.
export const DEFAULT_TIMEOUT_MS = 4000;

const DEFAULT_GATEWAY_URL = "http://gateway:8080";
const DEFAULT_CONTROL_API_URL = "http://control-api:8081";

function readinessUrl(baseUrl: string): string {
  return `${baseUrl.replace(/\/+$/, "")}/health/ready`;
}

export function serviceTargets(
  env: Record<string, string | undefined> = process.env,
): ServiceTarget[] {
  return [
    {
      id: "gateway",
      label: "Gateway",
      url: readinessUrl(env.GATEWAY_INTERNAL_URL || DEFAULT_GATEWAY_URL),
    },
    {
      id: "control-api",
      label: "Control API",
      url: readinessUrl(
        env.CONTROL_API_INTERNAL_URL || DEFAULT_CONTROL_API_URL,
      ),
    },
  ];
}

interface ReadinessBody {
  status: "ok" | "unavailable";
  checks: Record<string, string>;
}

function parseReadinessBody(value: unknown): ReadinessBody | null {
  if (typeof value !== "object" || value === null) return null;
  const { status, checks } = value as Record<string, unknown>;
  if (status !== "ok" && status !== "unavailable") return null;
  if (typeof checks !== "object" || checks === null) return null;
  const parsed: Record<string, string> = {};
  for (const [name, state] of Object.entries(checks)) {
    if (typeof state !== "string") return null;
    parsed[name] = state;
  }
  return { status, checks: parsed };
}

export async function checkService(
  target: ServiceTarget,
  options: { fetchImpl?: Fetch; timeoutMs?: number; now?: () => Date } = {},
): Promise<ServiceStatus> {
  const fetchImpl: Fetch = options.fetchImpl ?? fetch;
  const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
  const now = options.now ?? (() => new Date());

  const base = {
    id: target.id,
    label: target.label,
    checkedAt: now().toISOString(),
  };
  const unreachable = (httpStatus: number | null): ServiceStatus => ({
    ...base,
    state: "unreachable",
    httpStatus,
    latencyMs: null,
    checks: {},
  });

  const started = performance.now();
  let response: Response;
  try {
    response = await fetchImpl(target.url, {
      cache: "no-store",
      signal: AbortSignal.timeout(timeoutMs),
    });
  } catch {
    return unreachable(null);
  }
  const latencyMs = Math.round(performance.now() - started);

  let body: ReadinessBody | null;
  try {
    body = parseReadinessBody(await response.json());
  } catch {
    body = null;
  }
  if (body === null) return unreachable(response.status);

  const ready = response.status === 200 && body.status === "ok";
  return {
    ...base,
    state: ready ? "ok" : "unavailable",
    httpStatus: response.status,
    latencyMs,
    checks: body.checks,
  };
}

export async function getServiceStatuses(
  options: Parameters<typeof checkService>[1] & {
    targets?: ServiceTarget[];
  } = {},
): Promise<ServiceStatus[]> {
  const { targets = serviceTargets(), ...checkOptions } = options;
  return Promise.all(
    targets.map((target) => checkService(target, checkOptions)),
  );
}
