// HTTP client for the generated API. Handles JSON, auth headers, one automatic token refresh on 401,
// and turns error responses into ApiError (with per-field messages for 422 validation errors).
import { getTokens } from "./tokens";

// NEXT_PUBLIC_API_URL is inlined at build time; by default the API is this origin (see src/app/api).
const BASE_URL: string = process.env.NEXT_PUBLIC_API_URL ?? "";

export class ApiError extends Error {
  readonly status: number;
  readonly fieldErrors: Record<string, string>;
  readonly body: unknown;

  constructor(status: number, body: unknown) {
    const { message, fieldErrors } = parseErrorBody(status, body);
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.fieldErrors = fieldErrors;
    this.body = body;
  }
}

function parseErrorBody(status: number, body: unknown): { message: string; fieldErrors: Record<string, string> } {
  const fieldErrors: Record<string, string> = {};
  const detail = (body as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string") return { message: detail, fieldErrors };
  if (Array.isArray(detail)) {
    for (const item of detail as Array<{ loc?: unknown[]; msg?: string }>) {
      const loc = item.loc ?? [];
      const field = loc.length > 1 ? String(loc[loc.length - 1]) : "";
      if (field && item.msg && !fieldErrors[field]) fieldErrors[field] = item.msg;
    }
    return { message: "Please correct the highlighted fields.", fieldErrors };
  }
  const fallback: Record<number, string> = {
    401: "Please sign in.",
    403: "You do not have permission to do that.",
    404: "Not found.",
    409: "This conflicts with existing data.",
    429: "Too many attempts. Please wait and try again.",
  };
  return { message: fallback[status] ?? `Request failed (${status}).`, fieldErrors };
}

type RefreshHandler = () => Promise<boolean>;
let refreshHandler: RefreshHandler | null = null;

/** Registered by the auth provider; called once when a request gets 401. */
export function setRefreshHandler(handler: RefreshHandler | null): void {
  refreshHandler = handler;
}

export interface RequestOptions {
  body?: unknown;
  query?: Record<string, string | number | boolean | null | undefined>;
  /** internal: set to false on the retry after a refresh */
  retry?: boolean;
  signal?: AbortSignal;
}

export function buildUrl(path: string, query?: RequestOptions["query"]): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value !== undefined && value !== null && value !== "") params.set(key, String(value));
  }
  const qs = params.toString();
  return `${BASE_URL}${path}${qs ? `?${qs}` : ""}`;
}

export async function request<T>(method: string, path: string, options: RequestOptions = {}): Promise<T> {
  const headers: Record<string, string> = { Accept: "application/json" };
  if (options.body !== undefined) headers["Content-Type"] = "application/json";
  const tokens = getTokens();
  if (tokens?.accessToken) headers.Authorization = `Bearer ${tokens.accessToken}`;

  const response = await fetch(buildUrl(path, options.query), {
    method,
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    signal: options.signal,
  });

  if (response.status === 401 && options.retry !== false && tokens?.refreshToken && refreshHandler) {
    if (await refreshHandler()) return request<T>(method, path, { ...options, retry: false });
  }
  if (response.status === 204) return undefined as T;
  const isJson = (response.headers.get("content-type") ?? "").includes("application/json");
  const data: unknown = isJson ? await response.json().catch(() => null) : null;
  if (!response.ok) throw new ApiError(response.status, data);
  return data as T;
}
