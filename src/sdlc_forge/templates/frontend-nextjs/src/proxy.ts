// Runs before every request: a fresh CSP nonce (Next.js adds it to its own scripts) and the security headers.
import { NextResponse, type NextRequest } from "next/server";

import { contentSecurityPolicy, newNonce, SECURITY_HEADERS } from "./security";

export function proxy(request: NextRequest): NextResponse {
  const nonce = newNonce();
  const csp = contentSecurityPolicy(nonce, process.env.NODE_ENV === "development");
  const headers = new Headers(request.headers);
  headers.set("x-nonce", nonce);
  headers.set("Content-Security-Policy", csp);
  const response = NextResponse.next({ request: { headers } });
  response.headers.set("Content-Security-Policy", csp);
  for (const [name, value] of Object.entries(SECURITY_HEADERS)) response.headers.set(name, value);
  return response;
}

export const config = { matcher: "/:path*" };
