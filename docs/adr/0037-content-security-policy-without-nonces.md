# ADR 0037: A complete Content-Security-Policy, without nonces

- Status: Accepted
- Date: 2026-12-12

## Context

ADR 0021 shipped the console with a partial policy (`frame-ancestors`, `base-uri`,
`form-action`, `object-src`) and left a nonce-based script policy for Phase 7. A nonce
policy allows only the inline scripts that carry that request's random nonce, so an
injected script, which cannot know it, does not run.

Next.js 16's own guide (`node_modules/next/dist/docs/app/guides/content-security-policy.md`)
says that a nonce policy requires every page to be rendered per request, and that
**Partial Prerendering is incompatible with it**, because the prerendered shell is
shared by every visitor and cannot hold a per-request nonce. The console is built on
Cache Components with Partial Prefetching (AGENTS.md: "Next.js 16 with Cache
Components"), and its static shell is what makes it paint before the data arrives.

The guide also describes experimental Subresource Integrity (hashes of the script
*files*). It does not cover the inline scripts that carry the React Server Components
payload, it is marked experimental, and a broken build would show as a blank console.

## Decision

- Send a **complete** policy, without nonces, from `apps/web/src/lib/security-headers.ts`:
  `default-src 'self'`; scripts and styles from this origin and inline
  (`'unsafe-inline'`, and `'unsafe-eval'` only under `next dev`); images from this origin,
  `data:` and `blob:`; fonts, connections, manifests and workers from this origin only;
  no frames in or out (`frame-src 'none'`, `frame-ancestors 'none'`); no plugins; `<base>`
  and form targets limited to this origin. With it come `Cross-Origin-Opener-Policy:
  same-origin`, `Cross-Origin-Resource-Policy: same-origin`, `X-Frame-Options: DENY`,
  `nosniff`, `Referrer-Policy: same-origin` and a restrictive `Permissions-Policy`.
- Rely on what keeps scripts from being injected in the first place: React escapes
  everything it renders, the console renders every value from the API as text and uses no
  raw HTML (`dangerouslySetInnerHTML` appears nowhere; a review item in the release
  checklist), and the browser never calls a backend (ADR 0021), so even an injected script
  could only talk to the console's own origin, with the person's `HttpOnly` cookie it
  cannot read, and every change still needs a Server Action's origin check and the control
  API's CSRF token.
- `upgrade-insecure-requests` and HSTS are not in the application's headers, because the
  same image serves plain HTTP on 127.0.0.1 in development; the staging reverse proxy adds
  HSTS where the site is HTTPS.
- A unit test fixes the policy's shape (nothing from another origin; framing, plugins,
  base and form targets closed; eval only in development), the smoke test checks the
  header on a live page. The production build was also checked in a browser on
  2026-12-12: the sign-in, sign-up and status pages loaded and hydrated (their seven
  inline scripts ran) with no violation reported, while `eval` and a request to another
  origin were refused, so the policy is enforced and does not get in the console's way.

## Consequences

- An XSS bug in the console would not be stopped by the policy alone. The defences
  against it are the rendering rules above; that trade is written down in the threat
  model.
- Revisit when Next.js supports nonces with Partial Prerendering, or when hash-based
  policies cover inline scripts and leave experimental status. Turning Partial
  Prefetching and Cache Components off to get nonces would make every console page wait
  for all of its data, and is not worth it for the pilot.
