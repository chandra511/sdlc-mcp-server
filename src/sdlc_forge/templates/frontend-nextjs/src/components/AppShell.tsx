"use client";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import type { ReactNode } from "react";

import { APP_NAME } from "../app.config";
import { useAuth } from "../auth/AuthContext";
import { ENTITIES } from "../entities";
import { canDo } from "../meta";

export function AppShell({ children }: { children: ReactNode }) {
  const { enabled, user, logout } = useAuth();
  const router = useRouter();
  const pathname = usePathname() ?? "/";
  const active = (route: string) => pathname === route || pathname.startsWith(`${route}/`);
  return (
    <>
      <a className="skip-link" href="#main">
        Skip to content
      </a>
      <header className="topbar">
        <Link href="/" className="brand">
          {APP_NAME}
        </Link>
        <nav aria-label="Main">
          {ENTITIES.filter((e) => e.api.list && canDo(e, "list", user)).map((e) => (
            <Link key={e.name} href={e.route} className={active(e.route) ? "active" : undefined} aria-current={active(e.route) ? "page" : undefined}>
              {e.plural}
            </Link>
          ))}
        </nav>
        {enabled && (
          <div className="account">
            {user ? (
              <>
                <span className="muted">{String(user.email ?? "")}</span>
                <button
                  type="button"
                  className="link"
                  onClick={() => {
                    logout();
                    router.push("/login");
                  }}
                >
                  Sign out
                </button>
              </>
            ) : (
              <Link href="/login" className={active("/login") ? "active" : undefined}>
                Sign in
              </Link>
            )}
          </div>
        )}
      </header>
      <main id="main">{children}</main>
    </>
  );
}
