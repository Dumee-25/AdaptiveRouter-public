# ADR 0021: The console runs on the web server; the browser never calls the backends

- Status: Accepted
- Date: 2026-10-17

## Context

Phase 3's "secure key UI" is a web console for people who hold the most sensitive
data Tenax has: provider credentials, virtual keys and routing policy. The control
API has its own cookie sessions and CSRF protection (ADR 0018), so a single-page
app calling it directly from the browser would work, but it would put the API on the
public network, make its CORS rules part of the security boundary, and leave every
secret passing through browser code that other scripts share a page with.

## Decision

**The browser talks only to the web server.** Every page renders on the server and
every change is a Server Action. The web server calls the control API over the
internal network (`CONTROL_API_INTERNAL_URL`, read when a request is handled, not
baked into the build) and nothing in the browser holds an API address, a token or
a CSRF value.

**Sign-in is a plain form post to a route handler** (`/auth/login`, `/auth/signup`).
It checks the request came from this site (the `Origin` host against the host the
request was addressed to, or `Sec-Fetch-Site`), calls the control API, lifts the API's
`tenax_session` token out of its `Set-Cookie`, and sets its own `HttpOnly`,
`SameSite=Lax` cookie of the same name on the web origin (`Secure` everywhere but
development). A failed sign-in redirects back to the form with a short reason code
the page turns into words; an unknown code gets the generic message, so a link
cannot make the page say something of an attacker's choosing. The redirect target
(`next`) is honoured only if it is a path under `/console` with no `//`, backslash,
control character or `.`/`..` segment, and `Location` is always relative so it
cannot be pointed at another host or break behind a proxy.

**The request-time gates are layered, and only one is the boundary.**

1. `src/proxy.ts` (Next.js 16's replacement for middleware) sends a visitor with no
   session cookie to sign in before anything renders. It looks for the cookie and
   nothing else, so it is a convenience.
2. Every page and every Server Action calls `requireConsoleContext`, which asks the
   control API `GET /me` for that request: who this is, their memberships and, per
   role, their permissions. Nothing about identity or role is cached across
   requests or stored in the cookie.
3. The control API decides every request (ADR 0018). The console hiding a button a
   role cannot use is a courtesy; the same request made by hand is refused.

**Changes are Server Actions**, which carry the framework's own cross-site check.
They forward the session and the CSRF token to the control API. The organization
and project always come from the session and the person's remembered choice, which
is validated against their memberships, never from a form field.

**Secrets are shown once, in memory.** A new virtual key is returned in the action's
result state and rendered by a client component with a copy button; it is not in a
URL, a cookie, `localStorage` or a server cache, and leaving the page loses it. A
provider credential never comes back at all: only "last four" and the date it was
replaced. Pages for signed-in people and the sign-in forms are sent with
`Cache-Control: no-store`.

**The API's types are generated, not written.** `scripts/generate-api-types.mts`
turns the checked-in OpenAPI baseline into `control-api.types.ts`, and a test fails if
the two drift, so a change to the API that the console has not caught up with is a
red build, not a runtime surprise.

**Headers.** Every response carries `X-Content-Type-Options: nosniff`,
`Referrer-Policy: same-origin`, `X-Frame-Options: DENY`, a restrictive
`Permissions-Policy` and a *partial* Content-Security-Policy:
`frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'`.
These close framing, `<base>` injection, plugins and forms that post elsewhere.

**Policies are edited as JSON, validated by the server.** The console offers a JSON
editor with templates, a **Check** that runs the shared validator (stable error codes,
the same ones the CLI and API return), a diff against the active version, and
publish / activate / roll back / default / observe-mode controls. It does not offer a
structured form for every policy field: the policy schema is large and evolving, a
form that covers all of it duplicates the schema in UI code and drifts, and
validation already comes from the one package that defines it.

**Rendering.** Next.js 16 with Cache Components and Partial Prefetching: a static shell
(navigation, headings, skeletons) is prerendered and the content that depends on the
request streams in under `Suspense`. Anything request-specific (cookies, headers,
search parameters, the current time) is read inside a `Suspense` boundary after an
explicit opt-in to request time, so nothing about a person can end up in the shell.

**No invented data, no dead controls.** Empty states say "no data" or say what to do.
The overview's checklist is read from the API. Status is conveyed by words and a symbol,
never colour alone. A control appears only if the person's role allows it and the thing
it does exists.

## Consequences

- Running the console needs the web server in the path of every change. That is the
  trade for keeping the control API off the public network and out of browser code,
  and the web server has no database access of its own.
- The CSP does not restrict scripts. Next.js needs inline scripts to start a page, so a
  script policy has to be nonce-based, which is a Phase 7 hardening step. The headers
  above already remove the routes that do not need script to exploit.
- A session lives in two places that must agree: the control API's server-side row and
  the cookie. Signing out revokes the row and deletes the cookie; an expired row makes
  the next request redirect to sign-in.
- The console can show only what the API returns: no usage, spend or traces, which
  arrive with Insights (Phase 5), and no evaluation runs, which arrive with Lab
  (Phase 6).
- The console is English only; there is no localisation.
