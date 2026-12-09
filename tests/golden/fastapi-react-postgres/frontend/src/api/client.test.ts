import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, buildUrl, request, setRefreshHandler } from "./client";
import { getTokens, setTokens } from "./tokens";

function jsonResponse(status: number, body: unknown): Response {
  return new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
  setRefreshHandler(null);
});

describe("api client", () => {
  it("builds query strings without empty values", () => {
    expect(buildUrl("/api/v1/x", { limit: 5, sort: "", q: undefined, ok: true })).toBe("/api/v1/x?limit=5&ok=true");
  });

  it("sends JSON and the bearer token", async () => {
    setTokens({ accessToken: "acc", refreshToken: "ref" });
    const fetchMock = vi.fn().mockResolvedValue(jsonResponse(201, { id: 1 }));
    vi.stubGlobal("fetch", fetchMock);
    await expect(request("POST", "/api/v1/things", { body: { a: 1 } })).resolves.toEqual({ id: 1 });
    const [, init] = fetchMock.mock.calls[0];
    expect(init.headers.Authorization).toBe("Bearer acc");
    expect(init.headers["Content-Type"]).toBe("application/json");
    expect(init.body).toBe('{"a":1}');
  });

  it("turns 422 responses into field errors", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      jsonResponse(422, { detail: [{ loc: ["body", "email"], msg: "value is not a valid email address" }] }),
    ));
    const err = await request("POST", "/x", { body: {} }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(422);
    expect((err as ApiError).fieldErrors).toEqual({ email: "value is not a valid email address" });
  });

  it("uses the server's message for other errors", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse(409, { detail: "Already exists" })));
    await expect(request("POST", "/x")).rejects.toThrow("Already exists");
  });

  it("refreshes once on 401 and retries", async () => {
    setTokens({ accessToken: "old", refreshToken: "ref" });
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(401, { detail: "Token expired" }))
      .mockResolvedValueOnce(jsonResponse(200, { ok: true }));
    vi.stubGlobal("fetch", fetchMock);
    setRefreshHandler(async () => {
      setTokens({ accessToken: "new", refreshToken: "ref2" });
      return true;
    });
    await expect(request("GET", "/x")).resolves.toEqual({ ok: true });
    expect(fetchMock.mock.calls[1][1].headers.Authorization).toBe("Bearer new");
    expect(getTokens()?.refreshToken).toBe("ref2");
  });

  it("returns undefined for 204", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 204 })));
    await expect(request("DELETE", "/x")).resolves.toBeUndefined();
  });
});
