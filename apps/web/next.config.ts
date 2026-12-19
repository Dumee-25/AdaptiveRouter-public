import type { NextConfig } from "next";

import { securityHeaders } from "./src/lib/security-headers";

// Sent with every response; see the module for the policy and why.
const SECURITY_HEADERS = securityHeaders(
  process.env.NODE_ENV === "development",
);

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
