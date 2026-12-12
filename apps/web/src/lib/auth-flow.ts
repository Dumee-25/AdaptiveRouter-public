/**
 * Signing in on someone's behalf, for the two route handlers that take a form.
 *
 * The web server asks the control API to sign the person in, lifts the session
 * token out of its `Set-Cookie`, and holds it in this site's own `HttpOnly`
 * cookie. The browser never sees the control API, and the token never reaches
 * page script.
 */
import "server-only";

import { NextResponse } from "next/server";

import {
  ApiError,
  parseApiError,
  rawRequest,
  SESSION_COOKIE,
} from "@/lib/api-client";
import { controlApiConfig, cookiesSecure } from "@/lib/config";
import { extractSessionCookie, type SessionCookie } from "@/lib/session-cookie";

/** Fallback if the control API does not say how long the session lasts. */
const DEFAULT_SESSION_SECONDS = 12 * 60 * 60;

export type SignIn =
  { ok: true; cookie: SessionCookie } | { ok: false; error: ApiError };

export async function signIn(
  email: string,
  password: string,
  relayed: Record<string, string> = {},
): Promise<SignIn> {
  let response: Response;
  try {
    response = await rawRequest(controlApiConfig(), "/api/v1/auth/login", {
      method: "POST",
      body: { email, password },
      headers: relayed,
    });
  } catch (error) {
    if (error instanceof ApiError) return { ok: false, error };
    throw error;
  }
  if (!response.ok) {
    return {
      ok: false,
      error: parseApiError(response.status, await response.text()),
    };
  }
  const cookie = extractSessionCookie(
    response.headers.getSetCookie(),
    SESSION_COOKIE,
  );
  if (!cookie) {
    return {
      ok: false,
      error: new ApiError(
        502,
        "INTERNAL_ERROR",
        "The control API did not start a session.",
      ),
    };
  }
  return { ok: true, cookie };
}

/** A 303 to a path on this site, optionally starting the session. */
export function seeOther(
  location: string,
  session?: SessionCookie,
): NextResponse {
  // A relative Location: the server may not know the public address it is reached at.
  const response = new NextResponse(null, {
    status: 303,
    headers: { location },
  });
  if (session) {
    response.cookies.set(SESSION_COOKIE, session.value, {
      httpOnly: true,
      secure: cookiesSecure(),
      sameSite: "lax",
      path: "/",
      maxAge: session.maxAgeSeconds ?? DEFAULT_SESSION_SECONDS,
    });
  }
  return response;
}

export function refuseCrossSite(): NextResponse {
  return NextResponse.json(
    {
      error: {
        code: "FORBIDDEN",
        message: "That request did not come from this site.",
      },
    },
    { status: 403 },
  );
}
