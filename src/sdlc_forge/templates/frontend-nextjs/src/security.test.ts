// @vitest-environment node
import { NextRequest } from "next/server";
import { describe, expect, it } from "vitest";

import { proxy } from "./proxy";
import { contentSecurityPolicy, SECURITY_HEADERS } from "./security";

describe("security headers", () => {
  it("uses a strict policy in production", () => {
    const csp = contentSecurityPolicy("abc");
    for (const directive of [
      "default-src 'self'",
      "script-src 'self' 'nonce-abc' 'strict-dynamic'",
      "connect-src 'self'",
      "frame-ancestors 'none'",
      "object-src 'none'",
      "base-uri 'self'",
      "form-action 'self'",
    ]) {
      expect(csp).toContain(directive);
    }
    expect(csp).not.toContain("unsafe");
  });

  it("relaxes only what next dev needs", () => {
    expect(contentSecurityPolicy("abc", true)).toContain("'unsafe-eval'");
  });

  it("sets every header with a fresh nonce per request", () => {
    const first = proxy(new NextRequest("http://localhost/orders"));
    const second = proxy(new NextRequest("http://localhost/orders"));
    for (const [name, value] of Object.entries(SECURITY_HEADERS)) expect(first.headers.get(name)).toBe(value);
    expect(SECURITY_HEADERS["Cross-Origin-Embedder-Policy"]).toBe("require-corp");
    const nonce = /'nonce-([^']+)'/.exec(first.headers.get("Content-Security-Policy") ?? "")?.[1];
    expect(nonce).toBeTruthy();
    expect(second.headers.get("Content-Security-Policy")).not.toContain(nonce);
  });
});
