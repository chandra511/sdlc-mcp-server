import path from "node:path";

import type { NextConfig } from "next";

// Security headers (including the per-request CSP nonce) are set in src/proxy.ts; the API is reached through
// the route handlers in src/app/api, src/app/healthz and src/app/readyz, which read BACKEND_URL at request time.
const root = path.resolve(".");

const nextConfig: NextConfig = {
  output: "standalone",
  poweredByHeader: false,
  reactStrictMode: true,
  outputFileTracingRoot: root,
  turbopack: { root },
  allowedDevOrigins: ["127.0.0.1"],
};

export default nextConfig;
