"use client";
import Link from "next/link";

import { APP_NAME, AUTH_ENABLED } from "../app.config";
import { useAuth } from "../auth/AuthContext";
import { ENTITIES } from "../entities";
import { canDo } from "../meta";

export default function Home() {
  const { user } = useAuth();
  const visible = ENTITIES.filter((e) => e.api.list && canDo(e, "list", user));
  return (
    <section>
      <h1>{APP_NAME}</h1>
      {visible.length === 0 && AUTH_ENABLED && !user && (
        <p>
          <Link href="/login">Sign in</Link> to get started.
        </p>
      )}
      <ul className="cards">
        {visible.map((e) => (
          <li key={e.name}>
            <Link className="card" href={e.route}>
              {e.plural}
            </Link>
          </li>
        ))}
      </ul>
    </section>
  );
}
