"use client";
import { notFound } from "next/navigation";

import { AUTH_ENABLED } from "../../app.config";
import { RegisterPage } from "../../views/AuthPages";

export default function Page() {
  if (!AUTH_ENABLED) notFound();
  return <RegisterPage />;
}
