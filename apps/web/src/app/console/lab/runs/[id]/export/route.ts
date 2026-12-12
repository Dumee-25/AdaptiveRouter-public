/**
 * A finished Lab run's results as a file (CSV or JSON), downloaded through the
 * web server: the browser never calls the control API. The person's session is
 * read from its HttpOnly cookie and the API decides whether they may read the
 * run (lab.read in its organization; anyone else gets 404).
 */
import { connection } from "next/server";

import { rawRequest } from "@/lib/api-client";
import { controlApiConfig } from "@/lib/config";
import { getSession } from "@/lib/dal";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const FORMATS = new Set(["csv", "json"]);

function plain(status: number, message: string): Response {
  return new Response(message, {
    status,
    headers: {
      "content-type": "text/plain; charset=utf-8",
      "cache-control": "no-store",
    },
  });
}

export async function GET(
  request: Request,
  { params }: { params: Promise<{ id: string }> },
): Promise<Response> {
  await connection();
  const { id } = await params;
  const format = new URL(request.url).searchParams.get("format") ?? "json";
  if (!UUID.test(id) || !FORMATS.has(format)) return plain(404, "Not found.");
  const session = await getSession();
  if (!session) return plain(401, "Sign in to download Lab exports.");

  let upstream: Response;
  try {
    upstream = await rawRequest(
      controlApiConfig(),
      `/api/v1/lab/benchmarks/${id}/export`,
      { auth: { token: session.token }, query: { format }, timeoutMs: 60_000 },
    );
  } catch {
    return plain(503, "The control API is not reachable. Try again shortly.");
  }
  if (!upstream.ok) {
    const messages: Record<number, string> = {
      403: "Your role does not permit reading Lab runs.",
      404: "Not found.",
      409: "The run has not finished, so there is nothing to export yet.",
    };
    return plain(
      upstream.status in messages ? upstream.status : 502,
      messages[upstream.status] ?? "The export could not be read.",
    );
  }
  const body = await upstream.arrayBuffer();
  const type = format === "csv" ? "text/csv" : "application/json";
  return new Response(body, {
    status: 200,
    headers: {
      "content-type": `${type}; charset=utf-8`,
      // Built here, not copied from upstream: the name holds only the run's id.
      "content-disposition": `attachment; filename="tenax-lab-${id}.${format}"`,
      "cache-control": "no-store",
      "x-content-type-options": "nosniff",
    },
  });
}
