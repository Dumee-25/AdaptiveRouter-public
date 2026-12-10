import type { NextConfig } from "next";

/**
 * Sent with every response.
 *
 * The Content-Security-Policy is deliberately partial: Next.js needs inline
 * scripts to start the page, so a script policy would have to be nonce-based, which is a
 * later hardening step. These directives cost nothing and already close the
 * routes that do not need scripts to exploit: framing the console in another
 * site, injecting a <base> tag, plugins, and a form that posts somewhere else.
 */
const SECURITY_HEADERS = [
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "Referrer-Policy", value: "same-origin" },
  { key: "X-Frame-Options", value: "DENY" },
  {
    key: "Permissions-Policy",
    value: "camera=(), microphone=(), geolocation=(), payment=()",
  },
  {
    key: "Content-Security-Policy",
    value:
      "frame-ancestors 'none'; base-uri 'self'; form-action 'self'; object-src 'none'",
  },
];

/** Pages and routes for signed-in people, or that handle a password: never kept by a browser or a proxy. */
const NEVER_STORED = [{ key: "Cache-Control", value: "no-store" }];

const nextConfig: NextConfig = {
  // A self-contained server for the Docker image (see Dockerfile).
  output: "standalone",
  poweredByHeader: false,
  // Cache Components and Partial Prefetching are the create-next-app defaults
  // and become the only mode in the next major release.
  cacheComponents: true,
  partialPrefetching: true,
  async headers() {
    return [
      { source: "/:path*", headers: SECURITY_HEADERS },
      { source: "/console/:path*", headers: NEVER_STORED },
      { source: "/auth/:path*", headers: NEVER_STORED },
      { source: "/login", headers: NEVER_STORED },
      { source: "/signup", headers: NEVER_STORED },
    ];
  },
};

export default nextConfig;
