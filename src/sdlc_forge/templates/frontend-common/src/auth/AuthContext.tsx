import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";

import { authApi } from "../api/auth";
import { setRefreshHandler } from "../api/client";
import { getTokens, setTokens } from "../api/tokens";
import { AUTH_ENABLED } from "../app.config";
import type { CurrentUser } from "../meta";

interface AuthState {
  enabled: boolean;
  user: CurrentUser | null;
  loading: boolean;
  login: (email: string, password: string) => Promise<void>;
  register: (data: Record<string, unknown>) => Promise<void>;
  logout: () => void;
}

const AuthContext = createContext<AuthState | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<CurrentUser | null>(null);
  const [loading, setLoading] = useState<boolean>(AUTH_ENABLED && getTokens() !== null);

  const logout = useCallback(() => {
    setTokens(null);
    setUser(null);
  }, []);

  useEffect(() => {
    if (!AUTH_ENABLED) return;
    setRefreshHandler(async () => {
      const tokens = getTokens();
      if (!tokens) return false;
      try {
        const next = await authApi.refresh(tokens.refreshToken);
        setTokens({ accessToken: next.access_token, refreshToken: next.refresh_token });
        return true;
      } catch {
        setTokens(null);
        setUser(null);
        return false;
      }
    });
    if (getTokens()) {
      authApi
        .me()
        .then((me) => setUser(me))
        .catch(() => logout())
        .finally(() => setLoading(false));
    }
    return () => setRefreshHandler(null);
  }, [logout]);

  const login = useCallback(async (email: string, password: string) => {
    const tokens = await authApi.login(email, password);
    setTokens({ accessToken: tokens.access_token, refreshToken: tokens.refresh_token });
    setUser(await authApi.me());
  }, []);

  const register = useCallback(async (data: Record<string, unknown>) => {
    await authApi.register(data);
  }, []);

  const value = useMemo(
    () => ({ enabled: AUTH_ENABLED, user, loading, login, register, logout }),
    [user, loading, login, register, logout],
  );
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthState {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>");
  return ctx;
}
