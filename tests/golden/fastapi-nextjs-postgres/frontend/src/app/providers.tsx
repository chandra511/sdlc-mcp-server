"use client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useState, useSyncExternalStore, type ReactNode } from "react";

import { ApiError } from "../api/client";
import { AuthProvider } from "../auth/AuthContext";
import { AppShell } from "../components/AppShell";
import { Spinner } from "../components/ui";

const noop = () => () => {};

/** The app runs in the browser: tokens live in sessionStorage, so the server only renders a loading state. */
export function Providers({ children }: { children: ReactNode }) {
  const [client] = useState(
    () =>
      new QueryClient({
        defaultOptions: {
          queries: {
            staleTime: 15_000,
            retry: (count, error) => !(error instanceof ApiError && error.status < 500) && count < 2,
          },
        },
      }),
  );
  const inBrowser = useSyncExternalStore(noop, () => true, () => false);
  return (
    <QueryClientProvider client={client}>
      {inBrowser ? (
        <AuthProvider>
          <AppShell>{children}</AppShell>
        </AuthProvider>
      ) : (
        <Spinner />
      )}
    </QueryClientProvider>
  );
}
