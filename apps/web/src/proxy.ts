import { NextResponse, type NextRequest } from "next/server";

import { SESSION_COOKIE } from "@/lib/api-client";

/**
 * The first, cheap gate on the console: no session cookie, no console.
 *
 * This only looks for the cookie. Whether the session is still valid, and what
 * the person may do, is decided by the control API on every request (see
 * `lib/dal.ts` and each Server Action), so this is a convenience that sends a
 * signed-out visitor to the sign-in page before anything renders, not the
 * security boundary.
 */
export function proxy(request: NextRequest) {
  if (request.cookies.has(SESSION_COOKIE)) return NextResponse.next();

  const url = request.nextUrl.clone();
  const destination = `${url.pathname}${url.search}`;
  url.pathname = "/login";
  url.search = "";
  url.searchParams.set("next", destination);
  return NextResponse.redirect(url);
}

export const config = {
  matcher: ["/console", "/console/:path*"],
};
