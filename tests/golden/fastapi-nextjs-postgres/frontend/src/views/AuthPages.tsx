"use client";
import { useState, type FormEvent } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";

import { ApiError } from "../api/client";
import { REGISTER_FIELDS } from "../app.config";
import { useAuth } from "../auth/AuthContext";
import { FieldInput } from "../components/FieldInput";
import { ErrorBanner } from "../components/ui";
import { toPayload, type FieldMeta, type FormValues } from "../meta";

const LOGIN_FIELDS: FieldMeta[] = [
  { name: "email", label: "Email", type: "email", required: true, nullable: false },
  { name: "password", label: "Password", type: "string", required: true, nullable: false },
];

/** Only same-site paths are followed after sign-in (no open redirect). */
export function safeNext(next: string | null): string {
  return next && next.startsWith("/") && !next.startsWith("//") && !next.startsWith("/\\") ? next : "/";
}

export function LoginPage() {
  const { login } = useAuth();
  const router = useRouter();
  const [values, setValues] = useState<FormValues>({ email: "", password: "" });
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(String(values.email), String(values.password));
      router.replace(safeNext(new URLSearchParams(window.location.search).get("next")));
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="narrow">
      <h1>Sign in</h1>
      <form onSubmit={onSubmit} className="form" noValidate>
        <ErrorBanner error={error} />
        <FieldInput field={LOGIN_FIELDS[0]} value={values.email} onChange={(v) => setValues((p) => ({ ...p, email: v }))} />
        <div className="field">
          <label htmlFor="field-password">Password</label>
          <input
            id="field-password"
            type="password"
            autoComplete="current-password"
            required
            value={String(values.password)}
            onChange={(e) => setValues((p) => ({ ...p, password: e.target.value }))}
          />
        </div>
        <button type="submit" className="button primary" disabled={busy}>
          {busy ? "Signing in…" : "Sign in"}
        </button>
      </form>
      <p>
        No account? <Link href="/register">Create one</Link>
      </p>
    </section>
  );
}

export function RegisterPage() {
  const { register, login } = useAuth();
  const router = useRouter();
  const [values, setValues] = useState<FormValues>(() => Object.fromEntries(REGISTER_FIELDS.map((f) => [f.name, ""])));
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    const { payload, errors: found } = toPayload(REGISTER_FIELDS, values);
    setErrors(found);
    if (Object.keys(found).length) return;
    setBusy(true);
    setError(null);
    try {
      await register(payload);
      await login(String(payload.email), String(payload.password));
      router.replace("/");
    } catch (err) {
      setError(err);
      if (err instanceof ApiError) setErrors(err.fieldErrors);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="narrow">
      <h1>Create an account</h1>
      <form onSubmit={onSubmit} className="form" noValidate>
        <ErrorBanner error={error} />
        {REGISTER_FIELDS.map((f) => (
          <FieldInput key={f.name} field={f} value={values[f.name] ?? ""} error={errors[f.name]} onChange={(v) => setValues((p) => ({ ...p, [f.name]: v }))} />
        ))}
        <button type="submit" className="button primary" disabled={busy}>
          {busy ? "Creating…" : "Create account"}
        </button>
      </form>
      <p>
        Already registered? <Link href="/login">Sign in</Link>
      </p>
    </section>
  );
}
