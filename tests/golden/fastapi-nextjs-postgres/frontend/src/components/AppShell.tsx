"use client";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import type { ReactNode } from "react";

import { APP_NAME } from "../app.config";
import { useAuth } from "../auth/AuthContext";
import { navItems } from "../screens";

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
          {navItems(user).map((item) => (
            <Link key={item.route} href={item.route} className={active(item.route) ? "active" : undefined} aria-current={active(item.route) ? "page" : undefined}>
              {item.label}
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
