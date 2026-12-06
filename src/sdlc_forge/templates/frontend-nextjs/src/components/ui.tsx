"use client";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, type ReactNode } from "react";

import { ApiError } from "../api/client";
import { useAuth } from "../auth/AuthContext";

export function ErrorBanner({ error }: { error: unknown }) {
  if (!error) return null;
  const message = error instanceof ApiError || error instanceof Error ? error.message : "Something went wrong.";
  return (
    <div className="alert" role="alert">
      {message}
    </div>
  );
}

export function Spinner({ label = "Loading…" }: { label?: string }) {
  return (
    <p className="muted" role="status" aria-live="polite">
      {label}
    </p>
  );
}

/** Sends visitors who are not signed in to /login?next=<this page>. */
export function RequireAuth({ children }: { children: ReactNode }) {
  const { enabled, user, loading } = useAuth();
  const router = useRouter();
  const pathname = usePathname();
  const mustSignIn = enabled && !loading && !user;
  useEffect(() => {
    if (mustSignIn) router.replace(`/login?next=${encodeURIComponent(pathname ?? "/")}`);
  }, [mustSignIn, router, pathname]);
  if (!enabled) return <>{children}</>;
  if (loading || !user) return <Spinner />;
  return <>{children}</>;
}

export function Pagination({
  total,
  limit,
  offset,
  onChange,
}: {
  total: number;
  limit: number;
  offset: number;
  onChange: (offset: number) => void;
}) {
  if (total <= limit) return null;
  const page = Math.floor(offset / limit) + 1;
  const pages = Math.max(1, Math.ceil(total / limit));
  return (
    <nav className="pagination" aria-label="Pagination">
      <button type="button" onClick={() => onChange(Math.max(0, offset - limit))} disabled={offset === 0}>
        Previous
      </button>
      <span>
        Page {page} of {pages}
      </span>
      <button type="button" onClick={() => onChange(offset + limit)} disabled={offset + limit >= total}>
        Next
      </button>
    </nav>
  );
}
