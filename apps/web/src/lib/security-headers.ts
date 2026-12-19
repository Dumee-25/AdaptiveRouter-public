/**
 * Headers sent with every response (ADR 0021, ADR 0037).
 *
 * The Content-Security-Policy is complete but allows inline scripts and styles:
 * Next.js starts each page with inline scripts, and the only way to allow those
 * without 'unsafe-inline' is a per-request nonce, which Partial Prerendering and
 * Cache Components cannot carry (the prerendered shell is shared by everyone). So
 * scripts are limited to this origin and to what the page itself contains, and the
 * other directives close what does not need a script: framing, <base> injection,
 * plugins, forms and connections to other sites, and loading anything from
 * elsewhere. The console renders all data as text (no raw HTML), which is what
 * keeps inline scripts from being injectable.
 */
export function contentSecurityPolicy(development: boolean): string {
  const directives: Record<string, string[]> = {
    "default-src": ["'self'"],
    // 'unsafe-eval' only for the development server's fast refresh.
    "script-src": [
      "'self'",
      "'unsafe-inline'",
      ...(development ? ["'unsafe-eval'"] : []),
    ],
    "style-src": ["'self'", "'unsafe-inline'"],
    "img-src": ["'self'", "data:", "blob:"],
    "font-src": ["'self'"],
    "connect-src": ["'self'", ...(development ? ["ws:"] : [])],
    "manifest-src": ["'self'"],
    "worker-src": ["'self'"],
    "frame-src": ["'none'"],
    "object-src": ["'none'"],
    "base-uri": ["'self'"],
    "form-action": ["'self'"],
    "frame-ancestors": ["'none'"],
  };
  return Object.entries(directives)
    .map(([name, values]) => `${name} ${values.join(" ")}`)
    .join("; ");
}

export function securityHeaders(
  development: boolean,
): Array<{ key: string; value: string }> {
  return [
    { key: "X-Content-Type-Options", value: "nosniff" },
    { key: "Referrer-Policy", value: "same-origin" },
    { key: "X-Frame-Options", value: "DENY" },
    { key: "Cross-Origin-Opener-Policy", value: "same-origin" },
    { key: "Cross-Origin-Resource-Policy", value: "same-origin" },
    {
      key: "Permissions-Policy",
      value: "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
    },
    {
      key: "Content-Security-Policy",
      value: contentSecurityPolicy(development),
    },
  ];
}
