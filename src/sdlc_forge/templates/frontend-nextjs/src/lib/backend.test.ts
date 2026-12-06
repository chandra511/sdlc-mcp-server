// @vitest-environment node
import { afterEach, describe, expect, it, vi } from "vitest";

import { forward } from "./backend";

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe("backend forwarding", () => {
  it("keeps the method, path, query, body and auth header", async () => {
    vi.stubEnv("BACKEND_URL", "http://backend:8000/");
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ id: 1 }), { status: 201, headers: { "content-type": "application/json" } }),
    );
    vi.stubGlobal("fetch", fetchMock);
    const res = await forward(
      new Request("http://localhost:3100/api/v1/orders?limit=5", {
        method: "POST",
        headers: { authorization: "Bearer t", "content-type": "application/json", connection: "keep-alive" },
        body: JSON.stringify({ quantity: 2 }),
      }),
    );
    expect(res.status).toBe(201);
    expect(await res.json()).toEqual({ id: 1 });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe("http://backend:8000/api/v1/orders?limit=5");
    expect(init.method).toBe("POST");
    expect(new TextDecoder().decode(init.body)).toBe('{"quantity":2}');
    expect(init.headers.get("authorization")).toBe("Bearer t");
    expect(init.headers.get("connection")).toBeNull();
    expect(init.headers.get("x-forwarded-host")).toBe("localhost:3100");
  });

  it("answers 502 when the backend is down", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("fetch failed")));
    const res = await forward(new Request("http://localhost/healthz"), "/healthz");
    expect(res.status).toBe(502);
    expect(await res.json()).toEqual({ detail: "The API is not reachable." });
  });
});
