"use client";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect } from "react";

import { APP_NAME, AUTH_ENABLED } from "../app.config";
import { useAuth } from "../auth/AuthContext";
import { Spinner } from "../components/ui";
import { homeFor, navItems } from "../screens";

export default function Home() {
  const { user, loading } = useAuth();
  const router = useRouter();
  const home = loading ? null : homeFor(user);
  useEffect(() => {
    if (home) router.replace(home);
  }, [home, router]);
  if (loading || home) return <Spinner />;
  const visible = navItems(user);
  return (
    <section>
      <h1>{APP_NAME}</h1>
      {visible.length === 0 && AUTH_ENABLED && !user && (
        <p>
          <Link href="/login">Sign in</Link> to get started.
        </p>
      )}
      <ul className="cards">
        {visible.map((item) => (
          <li key={item.route}>
            <Link className="card" href={item.route}>
              {item.label}
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}
