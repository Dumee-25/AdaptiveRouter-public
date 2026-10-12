import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // A self-contained server for the Docker image (see Dockerfile).
  output: "standalone",
  poweredByHeader: false,
  // Cache Components and Partial Prefetching are the create-next-app defaults
  // and become the only mode in the next major release.
  cacheComponents: true,
  partialPrefetching: true,
};

export default nextConfig;
