import { connection } from "next/server";

import { getServiceStatuses } from "@/lib/service-status";

/** The same live readiness the page shows, as JSON (used by the smoke test). */
export async function GET() {
  await connection();
  const services = await getServiceStatuses();
  return Response.json(
    { services },
    { headers: { "cache-control": "no-store" } },
  );
}
