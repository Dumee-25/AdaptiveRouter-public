/** Liveness of the web server itself. Used by the Docker health check. */
export function GET() {
  return Response.json({ service: "web", status: "ok" });
}
